"""Stdlib-only HTTP client for the operator surface."""

from __future__ import annotations

import http.client
import importlib
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class _Unreachable(dict):
    """No HTTP conversation. A type of ours, not a field in a body.

    A server's JSON stays a plain dict, even when that JSON contains a
    ``_http_status`` of 0. Only this subclass means there was no connection.
    """


class _Refusal:
    """An HTTP conversation that is not a usable answer.

    ``words`` is stdout text for 400, 404, 409 and 422. ``sentence`` is our
    stderr tail (the number, or "the answer was not usable"). Neither one
    is chosen by reading a field of the body outside this module.
    """

    def __init__(self, status: int, words: str, sentence: str):
        self.status = status
        self.words = words
        self.sentence = sentence


class _Broken:
    """The body could not be read or was not JSON."""


_BROKEN = _Broken()


def asked_place(url: str) -> str:
    """``scheme://host:port`` with an IPv6 host in brackets.

    No user, path, or query. A port outside 0-65535 is still named, and
    this function does not raise for it.
    """
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return "the gateway"
    if parts.scheme == "file":
        return "file"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    if not (parts.scheme and netloc):
        return "the gateway"
    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        return f"{parts.scheme}://{netloc}"
    if not host:
        return f"{parts.scheme}://{netloc}"
    if ":" in host:
        host = f"[{host}]"
    if port is not None:
        return f"{parts.scheme}://{host}:{port}"
    return f"{parts.scheme}://{host}"


def _reason_of(reason: object) -> str:
    """Our words for one exception. A hang-up is checked before a bad line,
    because RemoteDisconnected is a BadStatusLine. The line itself, and any
    URL, are not copied.
    """
    if isinstance(reason, str):
        return reason
    if isinstance(reason, TimeoutError):
        return "timed out"
    if isinstance(reason, (
        http.client.RemoteDisconnected, ConnectionResetError,
        BrokenPipeError, ConnectionAbortedError,
    )):
        return "the connection closed"
    if isinstance(reason, http.client.BadStatusLine):
        return "the answer was not HTTP"
    if isinstance(reason, http.client.IncompleteRead):
        return "the answer was not usable"
    text = str(reason or "")
    if "://" in text:
        return "cannot be reached"
    return text or "cannot be reached"


def client_reason(exc: BaseException) -> str:
    """Why there was no HTTP answer, in our words.

    A redirect refusal keeps the sentence we already built. The bytes of a
    status line, and a Location, are not copied.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return "cannot be reached"
    if isinstance(exc, urllib.error.URLError):
        return _reason_of(exc.reason)
    return _reason_of(exc)


def asked_clause(url: str, detail: str, *secrets: str) -> str:
    """The place we asked, and why that was not an answer.

    Origin only: no user, path, or query, so a key sitting in any of those
    is not printed. A redirect refusal keeps our own sentence, which already
    leaves out the other address. Any other text that contains a URL is
    replaced, so a server's address cannot be repeated.
    """
    place = asked_place(url)
    text = " ".join((detail or "").split())
    for secret in secrets:
        if secret:
            text = text.replace(secret, "")
    if "redirect to another origin refused" in text:
        reason = text
    elif not text or "://" in text:
        reason = "cannot be reached"
    else:
        reason = text
    line = " ".join(f"{place} {reason}".split())
    for secret in secrets:
        if secret and secret in line:
            line = " ".join(line.replace(secret, "").split())
    return line


def _strip_controls(text: str) -> str:
    return "".join(ch for ch in text if 32 <= ord(ch) != 127)


def _one_line(raw: Any, token: str) -> str:
    """One stdout line. Control characters are dropped. A list becomes one line."""
    if isinstance(raw, list):
        text = " ".join(_one_line(item, "") for item in raw)
    elif isinstance(raw, str):
        text = _strip_controls(raw)
    elif isinstance(raw, dict):
        text = _strip_controls(json.dumps(raw, ensure_ascii=True))
    elif raw in (None, ""):
        text = ""
    else:
        text = _strip_controls(str(raw))
    text = " ".join(text.split())
    if token:
        text = text.replace(token, "")
    return text.strip()


def _words_of(parsed: Any, token: str) -> str:
    if isinstance(parsed, dict):
        return _one_line(parsed.get("detail", ""), token)
    if isinstance(parsed, list):
        return _one_line(parsed, token)
    return ""


def _refusal(status: int, parsed: Any, token: str, *, unusable: bool = False) -> _Refusal:
    if unusable:
        return _Refusal(status, "", "the answer was not usable")
    words = _words_of(parsed, token) if status in (400, 404, 409, 422) else ""
    if status in (401, 403):
        sentence = f"{status} check the token and what this name may read"
    else:
        sentence = str(status)
    return _Refusal(status, words, sentence)


def _read_parsed(fp: Any) -> Any:
    try:
        raw = fp.read()
    except Exception:
        return _BROKEN
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _BROKEN
    if text == "":
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return _BROKEN


def present(result: Any, place: str, *secrets: str) -> tuple[str, str] | None:
    """How to show a refusal or no connection. None when ``result`` is an answer.

    The stream is ``stdout`` or ``stderr``. The line is ours, or the words of
    400, 404, 409 and 422. Callers do not look at a status field.
    """
    if isinstance(result, _Unreachable):
        detail = result.get("detail")
        return ("stderr", asked_clause(place, detail if isinstance(detail, str) else "", *secrets))
    if isinstance(result, _Refusal):
        if result.words:
            return ("stdout", result.words)
        line = " ".join(f"{asked_place(place)} {result.sentence}".split())
        for secret in secrets:
            if secret and secret in line:
                line = " ".join(line.replace(secret, "").split())
        return ("stderr", line)
    return None


def _encode_outbound(body: Any) -> bytes:
    encode_outbound_json = importlib.import_module("swarph_cli.redact").encode_outbound_json
    return encode_outbound_json(body, caller="operator.request_json")


def request_json(
    method: str,
    url: str,
    token: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 20.0,
) -> dict[str, Any] | list[Any]:
    data = None if body is None else _encode_outbound(body)
    # An empty token is a plain download. Authorization is something of ours,
    # so a price list with no key must still follow a cross-origin redirect.
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    if method == "POST":
        importlib.import_module("swarph_cli.session_header").add_session_header(req)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            parsed = _read_parsed(resp)
            if parsed is _BROKEN or not isinstance(parsed, (dict, list)):
                return _refusal(status, None, token, unusable=True)
            if not 200 <= status < 300:
                return _refusal(status, parsed, token)
            return parsed
    except urllib.error.HTTPError as exc:
        status = exc.code if isinstance(exc.code, int) else 0
        try:
            parsed = _read_parsed(exc)
        except Exception:
            parsed = _BROKEN
        if not isinstance(status, int) or status <= 0:
            return _Unreachable({"detail": "cannot be reached", "_http_status": 0})
        if parsed is _BROKEN:
            return _refusal(status, None, token)
        return _refusal(status, parsed, token)
    except urllib.error.URLError as exc:
        return _Unreachable({"detail": client_reason(exc), "_http_status": 0})
    except (http.client.HTTPException, OSError) as exc:
        return _Unreachable({"detail": client_reason(exc), "_http_status": 0})
