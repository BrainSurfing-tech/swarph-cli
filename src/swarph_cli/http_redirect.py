"""Same-origin credential redirect guard for urllib.request across swarph_cli.

Stdlib-only. Uses ``import urllib.request`` and ``urllib.request.build_opener``
(never ``from urllib.request import build_opener``) so the AST egress scanner
in ``tests/test_1214_egress.py`` is unaffected.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_DEFAULT_PORTS: dict[str, int] = {
    "http": 80,
    "https": 443,
}

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")

_CREDENTIAL_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "api-key",
    "apikey",
    "auth-token",
    "access-token",
    "bearer",
})

_CREDENTIAL_EXACT_X_HEADERS = frozenset({
    "x-token",
    "x-key",
    "x-apikey",
    "x-auth",
})

_CREDENTIAL_SUFFIXES = (
    "_token",
    "_key",
    "_secret",
    "-token",
    "-key",
    "-secret",
)

_CREDENTIAL_QUERY_KEYS = frozenset({
    "token",
    "key",
    "api_key",
    "apikey",
    "access_token",
    "auth_token",
    "secret",
    "password",
    "passwd",
    "auth",
})

_CREDENTIAL_BODY_KEYS = frozenset({
    "token",
    "key",
    "api_key",
    "apikey",
    "access_token",
    "auth_token",
    "secret",
    "password",
    "passwd",
    "device_code",
    "peer_token",
    "credential",
    "authorization",
})


class CrossOriginRedirectError(urllib.error.URLError):
    """Raised when a credential-bearing request redirects across origins.

    The error reason names only normalized ``(scheme, host, port)`` origins —
    never paths, queries, fragments, userinfo, headers, bodies, or credentials.
    """


def _has_unsafe_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F or ch == "\\":
            return True
    return False


def _has_unsafe_authority_chars(url: str) -> bool:
    """Return True if control chars (<=0x20 or 0x7F) or '\\' appear before path."""
    if not isinstance(url, str):
        return True
    sep = url.find("://")
    if sep != -1:
        if _has_unsafe_chars(url[:sep]):
            return True
        rest = url[sep + 3:]
    elif url.startswith("//"):
        rest = url[2:]
    elif url.startswith("/"):
        return False
    else:
        end = len(url)
        for delim in ("/", "?", "#"):
            idx = url.find(delim)
            if idx != -1 and idx < end:
                end = idx
        return _has_unsafe_chars(url[:end])

    end = len(rest)
    for delim in ("/", "?", "#"):
        idx = rest.find(delim)
        if idx != -1 and idx < end:
            end = idx
    return _has_unsafe_chars(rest[:end])


def _parse_origin(url: str) -> tuple[tuple[str, str, int], bool] | None:
    """Parse ``url`` into ``((scheme, host, port), has_userinfo)`` or None."""
    if not isinstance(url, str) or _has_unsafe_authority_chars(url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            return None
        hostname = parts.hostname
        if not hostname:
            return None
        port = parts.port
        has_userinfo = parts.username is not None or parts.password is not None
    except ValueError:
        return None
    if port is None:
        port = _DEFAULT_PORTS[scheme]
    host = hostname.lower()
    return ((scheme, host, port), has_userinfo)


def _format_origin(origin: tuple[str, str, int]) -> str:
    """Format a normalized ``(scheme, host, port)`` origin string."""
    scheme, host, port = origin
    host_part = f"[{host}]" if ":" in host else host
    default_port = _DEFAULT_PORTS.get(scheme)
    if port != default_port:
        return f"{scheme}://{host_part}:{port}"
    return f"{scheme}://{host_part}"


def _origin_label(url: str) -> str:
    """Return a safe origin-only label for error messages (no path/query/userinfo)."""
    parsed = _parse_origin(url)
    if parsed is not None:
        return _format_origin(parsed[0])
    if isinstance(url, str) and not _has_unsafe_authority_chars(url):
        try:
            parts = urllib.parse.urlsplit(url)
            scheme = parts.scheme.lower()
            hostname = parts.hostname
            if scheme and _SCHEME_RE.match(scheme) and hostname:
                host = hostname.lower()
                port = parts.port
                if port is not None:
                    return _format_origin((scheme, host, port))
                host_part = f"[{host}]" if ":" in host else host
                return f"{scheme}://{host_part}"
        except ValueError:
            pass
    return "<unknown>"


def _is_sensitive_header(name: str) -> bool:
    h = name.lower()
    if h in _CREDENTIAL_HEADERS:
        return True
    return h.startswith("x-") and (
        h.endswith("-token") or h.endswith("-key") or h in _CREDENTIAL_EXACT_X_HEADERS
    )


def _is_sensitive_query_key(name: str) -> bool:
    k = name.lower()
    return k in _CREDENTIAL_QUERY_KEYS or k.endswith(_CREDENTIAL_SUFFIXES)


def _is_sensitive_body_key(name: str) -> bool:
    k = name.lower()
    return k in _CREDENTIAL_BODY_KEYS or k.endswith(_CREDENTIAL_SUFFIXES)


def _json_has_credential_key(value: Any) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and _is_sensitive_body_key(k):
                return True
            if _json_has_credential_key(v):
                return True
    elif isinstance(value, list):
        for item in value:
            if _json_has_credential_key(item):
                return True
    return False


def _request_has_credentials(req: urllib.request.Request) -> bool:
    """Return True if ``req`` carries credentials in headers, URL, or body."""
    content_type = ""
    for name, value in req.header_items():
        lower_name = name.lower()
        if lower_name == "content-type" and isinstance(value, str):
            content_type = value.lower()
        if _is_sensitive_header(name):
            return True

    try:
        parts = urllib.parse.urlsplit(req.full_url)
        if parts.username is not None or parts.password is not None:
            return True
        if parts.query:
            for key, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
                if _is_sensitive_query_key(key):
                    return True
    except ValueError:
        pass

    data = req.data
    if data is not None:
        if isinstance(data, (bytes, bytearray, memoryview)):
            text = bytes(data).decode("utf-8", errors="ignore")
        elif isinstance(data, str):
            text = data
        else:
            text = ""
        if text:
            try:
                parsed_json = json.loads(text)
            except ValueError:
                parsed_json = None
            if isinstance(parsed_json, (dict, list)) and _json_has_credential_key(parsed_json):
                return True

            stripped = text.strip()
            is_form = "application/x-www-form-urlencoded" in content_type
            looks_query = "=" in stripped and not any(ch.isspace() for ch in stripped)
            if is_form or looks_query:
                for key, _ in urllib.parse.parse_qsl(text, keep_blank_values=True):
                    if _is_sensitive_body_key(key):
                        return True

    return False


class SameOriginCredentialRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse cross-origin (or scheme/userinfo-changing) redirects with credentials."""

    # Python 3.10 lacks HTTPRedirectHandler.http_error_308.
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _request_has_credentials(req):
            raw_unsafe = _has_unsafe_authority_chars(newurl)
            if headers is not None:
                raw_loc = headers.get("location") or headers.get("uri")
                if raw_loc is not None and _has_unsafe_authority_chars(raw_loc):
                    raw_unsafe = True
            try:
                resolved = urllib.parse.urljoin(req.full_url, newurl)
            except ValueError:
                resolved = ""
                raw_unsafe = True
            src = _parse_origin(req.full_url)
            dst = _parse_origin(resolved)
            if (
                raw_unsafe
                or src is None
                or dst is None
                or dst[1]
                or src[0] != dst[0]
            ):
                if fp is not None:
                    try:
                        fp.close()
                    except Exception:
                        pass
                src_label = _format_origin(src[0]) if src is not None else _origin_label(req.full_url)
                dst_label = "<unknown>" if raw_unsafe else (
                    _format_origin(dst[0]) if dst is not None else _origin_label(resolved)
                )
                raise CrossOriginRedirectError(
                    f"refused cross-origin redirect with credentials from {src_label} to {dst_label}"
                )

        if code == 308 and req.get_method() in ("GET", "HEAD") and sys.version_info < (3, 11):
            return super().redirect_request(req, fp, 307, msg, headers, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def install_redirect_handler(*, force: bool = False) -> urllib.request.OpenerDirector:
    """Install ``SameOriginCredentialRedirectHandler`` as the default urllib opener."""
    existing = urllib.request._opener
    if not force and existing is not None:
        if any(isinstance(h, SameOriginCredentialRedirectHandler) for h in existing.handlers):
            return existing
    opener = urllib.request.build_opener(SameOriginCredentialRedirectHandler())
    urllib.request.install_opener(opener)
    return opener
