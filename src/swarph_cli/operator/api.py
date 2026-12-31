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
    """A connection that produced no HTTP answer.

    A server's JSON stays a plain dict, even when that JSON contains a
    ``_http_status`` of 0. Only this subclass means there was no answer.
    """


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


def client_reason(exc: BaseException) -> str:
    """Why there was no HTTP answer, in our words.

    A redirect refusal keeps the sentence we already built. The bytes of a
    status line, and a Location, are not copied.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return "cannot be reached"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, str):
            return reason
        if isinstance(reason, TimeoutError):
            return "timed out"
        if isinstance(reason, (ConnectionResetError, BrokenPipeError)):
            return "the connection closed"
        text = str(reason or "")
        if "://" in text:
            return "cannot be reached"
        return text or "cannot be reached"
    if isinstance(exc, http.client.BadStatusLine):
        return "the answer was not HTTP"
    if isinstance(exc, (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError)):
        return "the connection closed"
    if isinstance(exc, TimeoutError):
        return "timed out"
    return "cannot be reached"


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
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    if method == "POST":
        importlib.import_module("swarph_cli.session_header").add_session_header(req)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8") or "{}"
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"detail": raw or str(exc)}
        if isinstance(parsed, dict):
            parsed["_http_status"] = exc.code
            return parsed
        return {"detail": parsed, "_http_status": exc.code}
    except urllib.error.URLError as exc:
        return _Unreachable({"detail": client_reason(exc), "_http_status": 0})
    except (http.client.HTTPException, OSError) as exc:
        return _Unreachable({"detail": client_reason(exc), "_http_status": 0})
