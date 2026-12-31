"""Stdlib-only HTTP client for the operator surface."""

from __future__ import annotations

import importlib
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def asked_clause(url: str, detail: str, *secrets: str) -> str:
    """The place we asked, and why that was not an answer.

    Origin only: no user, path, or query, so a key sitting in any of those
    is not printed. A redirect refusal keeps our own sentence, which already
    leaves out the other address. Any other text that contains a URL is
    replaced, so a server's address cannot be repeated.
    """
    parts = urllib.parse.urlsplit(url or "")
    if parts.scheme == "file":
        place = "file"
    elif parts.scheme and parts.hostname:
        if parts.port is not None:
            place = f"{parts.scheme}://{parts.hostname}:{parts.port}"
        else:
            place = f"{parts.scheme}://{parts.hostname}"
    else:
        place = "the gateway"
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
            parsed.setdefault("_http_status", exc.code)
            return parsed
        return {"detail": parsed, "_http_status": exc.code}
    except urllib.error.URLError as exc:
        return {"detail": str(exc.reason if hasattr(exc, "reason") else exc),
                "_http_status": 0}
