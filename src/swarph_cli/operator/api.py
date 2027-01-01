"""Stdlib-only HTTP client for the operator surface."""

from __future__ import annotations

import http.client
import importlib
import json
import re
import sys
import unicodedata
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


class _NoBody(dict):
    """An empty body. Not the JSON object ``{}``.

    A dict so a 200 with no body is refused only by the line that names it,
    and a 204 is refused by its own line.
    """


_BROKEN = _Broken()
_NO_BODY = _NoBody()


# A host is kept only when every character is a letter, a digit, or one of
# these. ``\w`` is the letters (an umlaut included) and the underscore.
_HOST_OK = re.compile(r"[\w.:%-]+\Z")


def _ascii_port(parts: urllib.parse.SplitResult) -> str | None:
    """The port when it is ASCII digits, including one outside 0-65535.

    A token that is not digits is left out. It is not printed and it is
    not cleaned afterwards.
    """
    try:
        port = parts.port
    except ValueError:
        port = None
    else:
        return None if port is None else str(port)
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    if netloc.startswith("["):
        end = netloc.find("]")
        rest = netloc[end + 1:] if end >= 0 else ""
        token = rest[1:] if rest.startswith(":") else ""
    elif ":" in netloc:
        token = netloc.rsplit(":", 1)[1]
    else:
        token = ""
    if token.isascii() and token.isdigit():
        return token
    return None


def asked_place(url: str, *, fallback: str = "the gateway") -> str:
    """``scheme://host:port`` built from clean parts.

    The host is the hostname, and only when it matches ``_HOST_OK``. The
    port is kept only when it is ASCII digits. The scheme is kept only for
    http and https. Anything else is ``fallback``. A price address passes
    ``the price source``. Nothing is taken out afterwards.
    """
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return fallback
    if parts.scheme not in ("http", "https"):
        return fallback
    try:
        host = parts.hostname
    except ValueError:
        host = None
    if not host or _HOST_OK.fullmatch(host) is None:
        return fallback
    if ":" in host:
        host = f"[{host}]"
    port = _ascii_port(parts)
    if port is not None:
        return f"{parts.scheme}://{host}:{port}"
    return f"{parts.scheme}://{host}"


_OURS = (
    "timed out",
    "the connection closed",
    "the answer was not HTTP",
    "the answer was not usable",
    "the connection failed",
    "cannot be reached",
    "the price source is not a usable address",
)


def _port_sentence() -> str:
    """The port sentence of card #2256, by the name it has there. Not a copy."""
    return importlib.import_module("swarph_cli.http_redirect").PORT_SENTENCE


def _reason_of(reason: object) -> str | None:
    """Our words for one exception, or None when we have none.

    A hang-up is checked before a bad line, because RemoteDisconnected is a
    BadStatusLine. The exception's own text is not a sentence. A string is
    kept only when it is already one of ours, including a redirect refusal
    and the port sentence.
    """
    if isinstance(reason, str):
        text = " ".join(reason.split())
        if text.startswith("redirect to another origin refused"):
            return reason
        if text == _port_sentence():
            return text
        if text in _OURS:
            return text
        return None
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
    return None


def _known_sentence(exc: BaseException) -> str | None:
    """A sentence we already have for this exception, or None."""
    if isinstance(exc, urllib.error.HTTPError):
        return "cannot be reached"
    if isinstance(exc, urllib.error.URLError):
        return _reason_of(exc.reason)
    return _reason_of(exc)


def client_reason(exc: BaseException) -> str:
    """Why there was no HTTP answer, in our words.

    A redirect refusal keeps the sentence we already built. The bytes of a
    status line, and a Location, are not copied.
    """
    return _known_sentence(exc) or "the connection failed"


def _stderr_line(line: str) -> str:
    """Our own stderr line, with nothing taken out.

    The cleaner is for words of the server. A short secret here would eat
    the origin and the number.
    """
    return " ".join(line.split())


def asked_clause(url: str, detail: str, *secrets: str, fallback: str = "the gateway") -> str:
    """The place we asked, and why that was not an answer.

    Origin only: no user, path, or query, so a key sitting in any of those
    is not printed. A redirect refusal keeps our own sentence, which already
    leaves out the other address. Any other text that contains a URL is
    replaced, so a server's address cannot be repeated. Secrets are not
    applied: this line is ours.
    """
    del secrets
    place = asked_place(url, fallback=fallback)
    text = " ".join((detail or "").split())
    if "redirect to another origin refused" in text:
        reason = text
    elif not text or "://" in text:
        reason = "cannot be reached"
    else:
        reason = text
    return _stderr_line(f"{place} {reason}")


def _strip_controls(text: str) -> str:
    """Drop Unicode Cc and Cs. What remains can be shown."""
    return "".join(
        ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cs")
    )


def _secrets_of(url: str, token: str) -> tuple[str, ...]:
    """Bearer token, userinfo, and every query value. Never a path."""
    found: list[str] = []
    if token:
        found.append(token)
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        parts = None
    if parts is not None:
        for piece in (parts.username, parts.password):
            if piece:
                found.append(urllib.parse.unquote(piece))
        for pair in (parts.query or "").split("&"):
            if "=" not in pair:
                continue
            raw_value = pair.split("=", 1)[1]
            if not raw_value:
                continue
            found.append(urllib.parse.unquote(raw_value))
            found.append(raw_value)
    out: list[str] = []
    for item in found:
        if item and item not in out:
            out.append(item)
    return tuple(out)


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "")
    return " ".join(text.split()).strip()


def _one_line(raw: Any, secrets: tuple[str, ...]) -> str:
    """One stdout line. Cc and Cs are dropped. A list becomes one line."""
    if isinstance(raw, list):
        text = " ".join(_one_line(item, secrets) for item in raw)
    elif isinstance(raw, str):
        text = _strip_controls(raw)
    elif isinstance(raw, dict):
        text = _strip_controls(json.dumps(raw, ensure_ascii=True))
    elif raw in (None, ""):
        text = ""
    else:
        text = _strip_controls(str(raw))
    return _scrub(text, secrets)


def _words_of(parsed: Any, secrets: tuple[str, ...]) -> str:
    if isinstance(parsed, dict):
        return _one_line(parsed.get("detail", ""), secrets)
    if isinstance(parsed, list):
        return _one_line(parsed, secrets)
    return ""


def _refusal(
    status: int,
    parsed: Any,
    secrets: tuple[str, ...] | str = (),
    *,
    unusable: bool = False,
) -> _Refusal:
    if isinstance(secrets, str):
        secrets = (secrets,) if secrets else ()
    if unusable:
        return _Refusal(status, "", "the answer was not usable")
    words = _words_of(parsed, secrets) if status in (400, 404, 409, 422) else ""
    if status in (401, 403):
        sentence = f"{status} check the token and what this name may read"
    else:
        sentence = str(status)
    return _Refusal(status, words, sentence)


def _is_answer(parsed: Any, shape: str) -> bool:
    """An answer is an object. A list is an answer only when the call says so."""
    if shape == "list":
        return isinstance(parsed, list)
    return isinstance(parsed, dict)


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
        return _NO_BODY
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return _BROKEN


def present(
    result: Any, place: str, *secrets: str, fallback: str = "the gateway",
) -> list[tuple[str, str]]:
    """Lines for a refusal or no connection. Empty when ``result`` is an answer.

    Stderr is always our own line: the origin and our sentence, with nothing
    taken out. Words of 400, 404, 409 and 422 are a further stdout line, and
    those still pass the cleaner. Callers do not look at a status field.
    """
    if isinstance(result, _Unreachable):
        detail = result.get("detail")
        return [("stderr", asked_clause(
            place, detail if isinstance(detail, str) else "", fallback=fallback,
        ))]
    if isinstance(result, _Refusal):
        lines = [("stderr", _stderr_line(
            f"{asked_place(place, fallback=fallback)} {result.sentence}"
        ))]
        if result.words:
            held = tuple(secrets) + _secrets_of(place, "")
            lines.append(("stdout", _scrub(result.words, held)))
        return lines
    return []


def write_line(line: str, stream: Any | None = None) -> None:
    """One line on a stream. A terminal that cannot encode it still gets a line.

    No ``print`` call: the daemon's import closure reaches this module, and a
    bare print there is an unguarded console write.
    """
    out = stream if stream is not None else sys.stdout
    text = line if line.endswith("\n") else line + "\n"
    try:
        out.write(text)
        out.flush()
    except UnicodeEncodeError:
        enc = getattr(out, "encoding", None) or "ascii"
        safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
        out.write(safe)
        try:
            out.flush()
        except (OSError, ValueError):
            pass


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
    shape: str = "object",
) -> dict[str, Any] | list[Any]:
    data = None if body is None else _encode_outbound(body)
    # An empty token is a plain download. Authorization is something of ours,
    # so a price list with no key must still follow a cross-origin redirect.
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    secrets = _secrets_of(url, token)
    status = 0
    answered = False
    try:
        # Request construction is inside this block, so an address nobody
        # can parse is the same catch-all as a call that never completes.
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        if method == "POST":
            importlib.import_module("swarph_cli.session_header").add_session_header(req)
        # HTTPError is a response. This except only names it; it computes nothing.
        try:
            opened = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            opened = exc
        # The number is known as soon as the response exists, including when
        # enter, read, or exit raises, and when the body is missing.
        status = int(getattr(opened, "status", None) or getattr(opened, "code", None) or 200)
        answered = True
        with opened as resp:
            status = int(getattr(resp, "status", None) or getattr(resp, "code", None) or status)
            parsed = _read_parsed(resp)
        # Same lines for an answer and a refusal. A non-2xx number is that
        # number, including an empty or unreadable body. A 200 with no body
        # and a 204 are different lines, and both are unusable. A list on
        # 200 is not an answer. A list on 404 is still that refusal's words.
        if not 200 <= status < 300:
            if parsed is _BROKEN or parsed is _NO_BODY:
                return _refusal(status, None, secrets)
            return _refusal(status, parsed, secrets)
        if parsed is _NO_BODY and status != 204:
            return _refusal(status, None, secrets, unusable=True)
        if status == 204:
            return _refusal(status, None, secrets, unusable=True)
        if parsed is _BROKEN or not _is_answer(parsed, shape):
            return _refusal(status, None, secrets, unusable=True)
        return parsed
    except Exception as exc:
        # On purpose. This block is the call and the parse. One except
        # computes the sentence. A number already known, and not 2xx, is
        # that number. After the server has answered, anything else is
        # "the answer was not usable". Before that, a sentence we already
        # have (a redirect, a port, a hang-up) is kept, and the rest is
        # "the connection failed". The text of the exception is not shown.
        if isinstance(status, int) and status > 0 and not 200 <= status < 300:
            return _refusal(status, None, ())
        if answered:
            return _refusal(status or 200, None, (), unusable=True)
        sentence = _known_sentence(exc) or "the connection failed"
        return _Unreachable({"detail": sentence, "_http_status": 0})
