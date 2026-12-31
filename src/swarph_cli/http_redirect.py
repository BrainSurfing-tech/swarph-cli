"""A redirect to another origin never carries our headers along (card #2239)."""
from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request

# What may follow anywhere. Everything else counts as a credential, so a new
# name for a key is safe without anybody adding it here.
_HARMLESS = frozenset({
    "accept",
    "accept-encoding",
    "accept-language",
    "user-agent",
    "if-none-match",
    "if-modified-since",
    "range",
})

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str | None, int | None] | None:
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        return None
    if u.scheme not in _DEFAULT_PORTS or not u.hostname:
        return None
    if u.username is not None or u.password is not None:
        return None
    return u.scheme, u.hostname, port or _DEFAULT_PORTS[u.scheme]


def _format_origin(origin: tuple[str, str | None, int | None] | None) -> str:
    return "%s://%s:%s" % origin if origin else "<invalid>"


class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    # urllib drops the body and never repeats a POST with 307 or 308, so the
    # headers of the new request are all that could leave.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and any(h.lower() not in _HARMLESS for h in new.headers):
            here, there = _origin(req.full_url), _origin(new.full_url)
            if here is None or there is None or here != there:
                if fp is not None:
                    fp.close()
                raise urllib.error.URLError(
                    f"redirect refused, the request carries a credential: "
                    f"{_format_origin(here)} to {_format_origin(there)}"
                )
        return new


def install() -> None:
    urllib.request.install_opener(urllib.request.build_opener(SameOriginRedirect()))
