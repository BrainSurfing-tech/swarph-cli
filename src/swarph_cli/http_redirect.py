"""A request that carries anything of ours never follows to another origin (card #2239)."""
from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request

# What anybody would send. Every other header, a body or a query counts as
# ours, so a new name for a key is safe without anybody adding it here.
_HARMLESS = frozenset({"accept", "accept-encoding", "accept-language", "connection", "host",
                       "if-modified-since", "if-none-match", "range", "user-agent"})
_PORTS = {"http": 80, "https": 443}

# Card #2256. Callers take this by name. A second copy would drift.
PORT_SENTENCE = "a port in the address or in the proxy is not between 0 and 65535"


def _origin(url: str) -> tuple[str, str, int] | None:
    """None for anything but a plain http or https address; None equals nothing."""
    try:
        u = urllib.parse.urlsplit(url)
        port = _PORTS[u.scheme] if u.port is None else u.port
    except (KeyError, ValueError):
        return None
    if not u.hostname or u.username is not None or u.password is not None:
        return None
    return u.scheme, u.hostname, port


def _ours(req: urllib.request.Request) -> bool:
    return (getattr(req, "carried_ours", False) or req.data is not None or bool(urllib.parse.urlsplit(req.full_url).query)
            or any(name.lower() not in _HARMLESS for name, _ in req.header_items()))


def _port_is_real(place: str) -> bool:
    """The port as http.client finds it: behind the last colon that no bracket closes."""
    host = place.rpartition("@")[2]
    port = host[host.rfind(":") + 1:] if host.rfind(":") > host.rfind("]") else ""
    return not port or (port.isascii() and port.isdigit() and len(port.lstrip("0")) < 6 and int(port) < 65536)


class PortInRange(urllib.request.BaseHandler):
    """The system cuts a port to 16 bits: 99999 would reach whatever listens on 34463."""
    handler_order = 450  # after ProxyHandler has put its own address in, before the connection

    def http_open(self, req):
        # The place that is opened, and the one asked for, which a proxy opens for us. Decoded
        # as urllib does it, but never read as an address again: %2F would hide the port.
        try:
            asked = urllib.parse.unquote(urllib.parse.urlsplit(req.full_url).netloc)
        except ValueError:  # brackets that do not close
            asked = ":no"
        if not (_port_is_real(req.host) and _port_is_real(asked)):
            raise urllib.error.URLError(PORT_SENTENCE)

    https_open = ftp_open = http_open


class SameOriginRedirect(PortInRange, urllib.request.HTTPRedirectHandler):
    # Before urllib looks at the new address: its own refusals quote it in full.
    def http_error_302(self, req, fp, code, msg, headers):
        new = headers.get("location") or headers.get("uri")
        if new and _ours(req):
            here = _origin(req.full_url)
            try:
                there = _origin(urllib.parse.urljoin(req.full_url, new))
            except ValueError:
                there = None
            if here is None or here != there:
                if fp is not None:
                    fp.close()
                # The new address is the server's text and may quote us: not a word of it.
                raise urllib.error.URLError(
                    "redirect to another origin refused, the request carries something of ours (sent to %s)"
                    % ("%s://%s:%s" % here if here else "an unusable address"))
        return super().http_error_302(req, fp, code, msg, headers)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Body and query are gone after one hop on the same origin; the next must still know.
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.carried_ours = _ours(req)
        return new

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class _AtFirstUse(urllib.request.OpenerDirector):
    """Built at the first request, as urllib does, so it sees the proxy settings of that moment."""

    def open(self, *args, **kwargs):
        opener = urllib.request.build_opener(SameOriginRedirect())
        urllib.request.install_opener(opener)
        return opener.open(*args, **kwargs)


def install() -> None:
    urllib.request.install_opener(_AtFirstUse())
