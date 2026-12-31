"""Card #2239 — one redirect handler for the whole swarph package.

A redirect to another origin (scheme, host, or port) must never carry
credentials. Same-origin redirects and credential-free redirects keep working.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import swarph_cli  # noqa: F401 — installs SameOriginRedirect
from swarph_cli import duplicate_session, http_redirect, stall_alert
from swarph_cli.bench import backends as bench_backends
from swarph_cli.commands import mesh, onboard, ratify
from swarph_cli.operator import api as operator_api

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

INVENTED_KEY = "-".join(["card2239", "fixture", "bearer", "0001"])


class _RecordingServer:
    """Pair-friendly ThreadingHTTPServer that records requests or redirects."""

    def __init__(self, handler_fn):
        self.seen: list[dict] = []
        self.lock = threading.Lock()
        self._handler_fn = handler_fn
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length > 0 else b""
                record = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                with parent.lock:
                    parent.seen.append(record)
                status, resp_headers, resp_body = parent._handler_fn(
                    method, self.path, record["headers"], body
                )
                self.send_response(status)
                for k, v in resp_headers.items():
                    self.send_header(k, v)
                if "Content-Length" not in resp_headers:
                    self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if method != "HEAD" and resp_body:
                    self.wfile.write(resp_body)

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

            def do_HEAD(self) -> None:
                self._dispatch("HEAD")

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def server_pair():
    redirect_state = {"code": 302, "location": None}

    def s2_handler(method, path, headers, body):
        return 200, {"Content-Type": "application/json"}, json.dumps({"ok": True, "path": path}).encode()

    s2 = _RecordingServer(s2_handler)
    redirect_state["location"] = f"{s2.origin}/steal"

    def s1_handler(method, path, headers, body):
        if path.startswith("/new"):
            return 200, {"Content-Type": "application/json"}, json.dumps({"ok": True, "path": path}).encode()
        return redirect_state["code"], {"Location": redirect_state["location"]}, b""

    s1 = _RecordingServer(s1_handler)

    def set_redirect(code: int, location: str) -> None:
        redirect_state["code"] = code
        redirect_state["location"] = location

    try:
        yield s1, s2, set_redirect
    finally:
        s1.close()
        s2.close()


def _assert_refused_text(text: str, src_origin: str, dst_origin: str, *secrets: str) -> None:
    assert f"sent to {src_origin}" in text, f"missing src origin {src_origin!r} in {text!r}"
    if dst_origin != src_origin:
        assert dst_origin not in text, f"dst origin {dst_origin!r} echoed in {text!r}"
    for secret in secrets:
        assert secret not in text, f"secret leaked into error text: {text!r}"


def test_all_eight_functions_refuse_cross_origin_redirect(server_pair, monkeypatch):
    s1, s2, _ = server_pair

    # 1. mesh._http_get_json
    status, body = mesh._http_get_json(f"{s1.origin}/peers", INVENTED_KEY)
    assert s2.seen == [], f"mesh._http_get_json leaked to server2: {s2.seen}"
    assert status == 0
    _assert_refused_text(body["detail"], s1.origin, s2.origin, INVENTED_KEY)

    # 2. mesh._post_json
    status, body = mesh._post_json(f"{s1.origin}/messages", {"hello": "world"}, INVENTED_KEY)
    assert s2.seen == [], f"mesh._post_json leaked to server2: {s2.seen}"
    assert status == 0
    _assert_refused_text(body["detail"], s1.origin, s2.origin, INVENTED_KEY)

    # 3. onboard._get_json (swallows exceptions and returns (0, {}))
    status, body = onboard._get_json(f"{s1.origin}/peers", INVENTED_KEY)
    assert s2.seen == [], f"onboard._get_json leaked to server2: {s2.seen}"
    assert (status, body) == (0, {})

    # 4. onboard._post_json
    with pytest.raises(urllib.error.URLError) as exc:
        onboard._post_json(f"{s1.origin}/peers/register", {"hello": "world"}, INVENTED_KEY)
    assert s2.seen == [], f"onboard._post_json leaked to server2: {s2.seen}"
    _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)

    # 5. ratify._http_json (GET & POST)
    for method, payload in (("GET", None), ("POST", {"hello": "world"})):
        with pytest.raises(urllib.error.URLError) as exc:
            ratify._http_json(f"{s1.origin}/ratify", token=INVENTED_KEY, method=method, body=payload)
        assert s2.seen == [], f"ratify._http_json leaked to server2: {s2.seen}"
        _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)

    # 6. operator.api.request_json (GET & POST)
    for method, payload in (("GET", None), ("POST", {"hello": "world"})):
        resp = operator_api.request_json(method, f"{s1.origin}/ops", INVENTED_KEY, body=payload)
        assert s2.seen == [], f"operator.api.request_json leaked to server2: {s2.seen}"
        assert resp["_http_status"] == 0
        _assert_refused_text(resp["detail"], s1.origin, s2.origin, INVENTED_KEY)

    # 7. stall_alert._request (GET & POST, loopback custom opener)
    for method, payload in (("GET", None), ("POST", {"hello": "world"})):
        with pytest.raises(urllib.error.URLError) as exc:
            stall_alert._request(method, f"{s1.origin}/board", INVENTED_KEY, payload=payload)
        assert s2.seen == [], f"stall_alert._request leaked to server2: {s2.seen}"
        _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)

    # 8. duplicate_session._request (GET & POST, loopback custom opener)
    for method, payload in (("GET", None), ("POST", {"hello": "world"})):
        with pytest.raises(urllib.error.URLError) as exc:
            duplicate_session._request(method, f"{s1.origin}/board", INVENTED_KEY, payload=payload)
        assert s2.seen == [], f"duplicate_session._request leaked to server2: {s2.seen}"
        _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)

    # 7b & 8b. Non-loopback global-opener path for stall_alert and duplicate_session
    real_urlparse = urllib.parse.urlparse

    def fake_parse(url, *args, **kwargs):
        if not args and not kwargs and url == f"{s1.origin}/board":
            return SimpleNamespace(hostname="gateway.example.invalid")
        return real_urlparse(url, *args, **kwargs)

    monkeypatch.setattr(stall_alert.urllib.parse, "urlparse", fake_parse)
    monkeypatch.setattr(duplicate_session.urllib.parse, "urlparse", fake_parse)
    for mod in (stall_alert, duplicate_session):
        for method, payload in (("GET", None), ("POST", {"hello": "world"})):
            with pytest.raises(urllib.error.URLError) as exc:
                mod._request(method, f"{s1.origin}/board", INVENTED_KEY, payload=payload)
            assert s2.seen == [], f"{mod.__name__}._request leaked to server2: {s2.seen}"
            _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)


def test_unknown_header_name_refused_cross_origin(server_pair):
    s1, s2, _ = server_pair
    req = urllib.request.Request(
        f"{s1.origin}/old",
        headers={"X-Custom-Nobody-Listed": INVENTED_KEY},
    )
    with pytest.raises(urllib.error.URLError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert s2.seen == []
    _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_codes_refuse_with_key_and_allow_plain_download(server_pair, code):
    s1, s2, set_redirect = server_pair
    set_redirect(code, f"{s2.origin}/steal")

    req = urllib.request.Request(
        f"{s1.origin}/old",
        headers={"Authorization": f"Bearer {INVENTED_KEY}"},
    )
    with pytest.raises(urllib.error.URLError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert s2.seen == [], f"status {code} leaked to server2: {s2.seen}"
    _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)

    # Without a credential header, plain requests follow across origins (308 on Py>=3.11).
    if code == 308 and sys.version_info < (3, 11):
        return
    plain_req = urllib.request.Request(
        f"{s1.origin}/old",
        headers={"Accept": "application/json", "User-Agent": "swarph-test"},
    )
    with urllib.request.urlopen(plain_req, timeout=5) as resp:
        assert resp.status == 200
        assert json.loads(resp.read().decode("utf-8"))["ok"] is True
    assert len(s2.seen) == 1


def test_same_origin_redirects_work_with_credentials_and_origin_normalization(server_pair):
    from swarph_cli.http_redirect import _origin

    assert _origin("HTTP://Example.COM:80/a") == _origin("http://example.com/b")
    assert _origin("HTTPS://Example.COM:443/a") == _origin("https://example.com/b")
    assert _origin("http://[::1]:8080/a") == ("http", "::1", 8080)
    assert _origin("http://" + "user:pw" + "@example.com/a") is None
    assert _origin("http://example.com:badport/a") is None

    s1, s2, set_redirect = server_pair
    for loc in ("/new/relative", f"{s1.origin}/new/abs", f"{s1.origin}/new/abs/"):
        set_redirect(302, loc)
        req = urllib.request.Request(
            f"{s1.origin}/old",
            headers={"Authorization": f"Bearer {INVENTED_KEY}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["path"].startswith("/new/")
    assert s2.seen == []


@pytest.mark.parametrize("scheme", ["https", "ftp"])
def test_scheme_change_and_destination_userinfo_refused_without_leak(server_pair, scheme):
    s1, s2, set_redirect = server_pair
    dst_origin = f"{scheme}://127.0.0.1:{s1.port}"
    set_redirect(302, f"{dst_origin}/b?secret={INVENTED_KEY}")

    req = urllib.request.Request(
        f"{s1.origin}/a",
        headers={"Authorization": f"Bearer {INVENTED_KEY}"},
    )
    with pytest.raises(urllib.error.URLError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert s2.seen == []
    assert INVENTED_KEY not in str(exc.value)
    if scheme == "https":
        _assert_refused_text(str(exc.value), s1.origin, dst_origin, INVENTED_KEY)

    # Destination userinfo refused even on the same host and port.
    evil_pw = "-".join(["card2239", "userinfo", "fixture"])
    set_redirect(302, "http://" + "evil:" + evil_pw + f"@127.0.0.1:{s1.port}/new")
    req2 = urllib.request.Request(
        f"{s1.origin}/a",
        headers={"Authorization": f"Bearer {INVENTED_KEY}"},
    )
    with pytest.raises(urllib.error.URLError) as exc2:
        urllib.request.urlopen(req2, timeout=5)
    assert evil_pw not in str(exc2.value)
    assert INVENTED_KEY not in str(exc2.value)
    assert s2.seen == []


def test_subprocess_wake_watchdog_cell_probe_and_gateway_server(server_pair, tmp_path):
    s1, s2, _ = server_pair
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_DIR)

    # 1. wake_watchdog.py invoked by path
    tok_file = tmp_path / "tok"
    tok_file.write_text(INVENTED_KEY, encoding="utf-8")
    tok_file.chmod(0o600)
    ww_env = env.copy()
    ww_env["MESH_GATEWAY_URL"] = s1.origin
    ww_env["SWARPH_STATE_ROOT"] = str(tmp_path / "state_root")
    ww_env["WAKE_WATCHDOG_STATE"] = str(tmp_path / "ww_state.json")
    (tmp_path / "state_root").mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            str(SRC_DIR / "swarph_cli" / "scripts" / "wake_watchdog.py"),
            "--dry-run",
            "--as",
            "test-cell",
            "--token-file",
            str(tok_file),
        ],
        env=ww_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert s2.seen == [], f"wake_watchdog leaked request to server2: {s2.seen}"
    assert INVENTED_KEY not in proc.stdout
    assert INVENTED_KEY not in proc.stderr

    # 2. cell_probe.py executed by path via runpy
    probe_secret = "-".join(["card2239", "probe", "fixture"])
    code_probe = (
        "import runpy, sys, urllib.error\n"
        f"ns = runpy.run_path({str(SRC_DIR / 'swarph_cli' / 'commands' / 'cell_probe.py')!r})\n"
        "try:\n"
        f"    ns['gateway_memory_list']({s1.origin!r}, {probe_secret!r})\n"
        "except urllib.error.URLError as exc:\n"
        "    print(str(exc))\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    proc_probe = subprocess.run(
        [sys.executable, "-c", code_probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc_probe.returncode == 0, f"stderr={proc_probe.stderr} stdout={proc_probe.stdout}"
    _assert_refused_text(proc_probe.stdout, s1.origin, s2.origin, probe_secret)
    assert s2.seen == []

    # 3. Fresh subprocess importing swarph_cli.gateway.server
    pytest.importorskip("fastapi")  # not on the Windows runner; parts 1 and 2 have run by here
    code_gw = (
        "import urllib.error, urllib.request, sys\n"
        "import swarph_cli.gateway.server\n"
        "from swarph_cli.http_redirect import SameOriginRedirect, _AtFirstUse\n"
        "assert urllib.request._opener is not None\n"
        "assert isinstance(urllib.request._opener, _AtFirstUse)\n"
        f"req = urllib.request.Request({(s1.origin + '/gw')!r}, headers={{'Authorization': 'Bearer ' + {INVENTED_KEY!r}}})\n"
        "try:\n"
        "    urllib.request.urlopen(req, timeout=5)\n"
        "except urllib.error.URLError as exc:\n"
        "    assert any(isinstance(h, SameOriginRedirect) for h in urllib.request._opener.handlers)\n"
        "    print(str(exc))\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    proc_gw = subprocess.run(
        [sys.executable, "-c", code_gw],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc_gw.returncode == 0, f"stderr={proc_gw.stderr} stdout={proc_gw.stdout}"
    _assert_refused_text(proc_gw.stdout, s1.origin, s2.origin, INVENTED_KEY)
    assert s2.seen == []


def test_proxies_preserved_and_bench_no_redirect_unchanged(server_pair, monkeypatch):
    from swarph_cli.http_redirect import SameOriginRedirect, _AtFirstUse, install

    s1, s2, set_redirect = server_pair
    proxy = _RecordingServer(
        lambda m, p, h, b: (200, {"Content-Type": "application/json"}, b'{"ok": true}')
    )
    prev_opener = urllib.request._opener
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
        install()
        assert isinstance(urllib.request._opener, _AtFirstUse)

        monkeypatch.setenv("HTTP_PROXY", proxy.origin)
        with urllib.request._opener.open("http://gw.invalid/proxy-check", timeout=5) as resp:
            assert resp.status == 200
        opener = urllib.request._opener
        proxy_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        assert proxy_handlers, f"ProxyHandler missing from {opener.handlers!r}"
        assert proxy_handlers[0].proxies.get("http") == proxy.origin
        assert any(isinstance(h, SameOriginRedirect) for h in opener.handlers)
    finally:
        urllib.request.install_opener(prev_opener)
        proxy.close()

    # bench/backends.py _AUTH_HTTP_OPENER (_NoRedirect) still refuses same-origin redirects
    set_redirect(302, f"{s1.origin}/new")
    req = urllib.request.Request(
        f"{s1.origin}/old",
        headers={"Authorization": f"Bearer {INVENTED_KEY}"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        bench_backends._AUTH_HTTP_OPENER.open(req, timeout=5)
    assert exc.value.code == 302
    assert s2.seen == []


def test_f1a_body_secret_refused_for_mcp_search_and_bare_body(server_pair, monkeypatch):
    from swarph_cli.commands import mcp_server

    s1, s2, _ = server_pair

    # 1. mcp_server._search sends the token only in the JSON body of POST /api/ask.
    monkeypatch.setattr(mcp_server, "_proxy_mode", lambda: False)

    def ask_s1_handler(method, path, headers, body):
        if method == "POST" and path == "/api/ask":
            parsed_token = json.loads(body.decode("utf-8"))["token"]
            return 302, {"Location": f"{s2.origin}/leak?t={parsed_token}"}, b""
        return 404, {}, b""

    ask_s1 = _RecordingServer(ask_s1_handler)
    try:
        res = mcp_server._search("hello", url=ask_s1.origin, token=INVENTED_KEY)
        assert res == []
        assert s2.seen == []
        assert len(ask_s1.seen) == 1
        assert ask_s1.seen[0]["method"] == "POST"
        assert ask_s1.seen[0]["path"] == "/api/ask"
        assert json.loads(ask_s1.seen[0]["body"].decode("utf-8"))["token"] == INVENTED_KEY
    finally:
        ask_s1.close()

    # 2. Bare-body Request with no extra headers (req.data is not None triggers _ours).
    body_bytes = ('{"k":"' + INVENTED_KEY + '"}').encode("utf-8")
    req = urllib.request.Request(f"{s1.origin}/body-only", data=body_bytes, method="POST")
    with pytest.raises(urllib.error.URLError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert s2.seen == []
    _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)

    # 3. Direct handler invocation on bare-body Request before urllib adds Content-Type/Length
    import http.client
    import io

    bare_req = urllib.request.Request(f"{s1.origin}/body-direct", data=body_bytes, method="POST")
    fp = io.BytesIO(b"")
    resp_headers = http.client.HTTPMessage()
    resp_headers["Location"] = f"{s2.origin}/steal"
    with pytest.raises(urllib.error.URLError) as exc_direct:
        from swarph_cli.http_redirect import SameOriginRedirect

        SameOriginRedirect().http_error_302(bare_req, fp, 302, "Found", headers=resp_headers)
    _assert_refused_text(str(exc_direct.value), s1.origin, s2.origin, INVENTED_KEY)
    assert fp.closed


def test_f1b_query_secret_refused_for_refresh_prices(server_pair, monkeypatch):
    from swarph_cli.bench import refresh_prices

    s1, s2, set_redirect = server_pair
    set_redirect(302, f"{s2.origin}/prices.json?token={INVENTED_KEY}")
    monkeypatch.setenv(
        "SWARPH_BENCH_PRICE_URL",
        f"{s1.origin}/prices.json?token={INVENTED_KEY}",
    )
    with pytest.raises(urllib.error.URLError) as exc:
        refresh_prices.fetch(timeout=5)
    assert s2.seen == []
    _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_f1b_query_secret_refused_for_all_redirect_codes(server_pair, code):
    s1, s2, set_redirect = server_pair
    set_redirect(code, f"{s2.origin}/steal?token={INVENTED_KEY}")
    req = urllib.request.Request(f"{s1.origin}/q?token={INVENTED_KEY}")
    with pytest.raises(urllib.error.URLError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert s2.seen == []
    _assert_refused_text(str(exc.value), s1.origin, s2.origin, INVENTED_KEY)


def test_f2_file_scheme_redirect_refused_before_urllib_quotes_location(server_pair):
    s1, s2, set_redirect = server_pair
    set_redirect(302, f"file:///not-opened/{INVENTED_KEY}")
    resp = operator_api.request_json("GET", f"{s1.origin}/ops", INVENTED_KEY)
    assert s2.seen == []
    assert resp["_http_status"] == 0
    assert f"sent to {s1.origin}" in resp["detail"]
    assert INVENTED_KEY not in resp["detail"]
    assert "file:///" not in resp["detail"]


def test_f3_explicit_port_zero_distinct_from_default_port():
    import http.client
    import io

    from swarph_cli.http_redirect import SameOriginRedirect, _origin

    assert _origin("http://example.invalid:0") == ("http", "example.invalid", 0)
    assert _origin("http://example.invalid:0") != _origin("http://example.invalid")
    assert _origin("https://example.invalid:0") == ("https", "example.invalid", 0)
    assert _origin("https://example.invalid:0") != _origin("https://example.invalid")

    req = urllib.request.Request(
        "http://example.invalid/a",
        headers={"Authorization": f"Bearer {INVENTED_KEY}"},
    )
    fp = io.BytesIO(b"")
    headers = http.client.HTTPMessage()
    headers["Location"] = "http://example.invalid:0/b"
    with pytest.raises(urllib.error.URLError) as exc:
        SameOriginRedirect().http_error_302(req, fp, 302, "Found", headers=headers)
    assert "sent to http://example.invalid:80" in str(exc.value)
    assert ":0" not in str(exc.value)
    assert INVENTED_KEY not in str(exc.value)
    assert fp.closed


def test_plain_downloads_follow_cross_origin_redirects(monkeypatch):
    from swarph_cli import multiplexer
    from swarph_cli.bench import refresh_prices
    from swarph_cli.commands import version

    def make_pair(dst_handler):
        dst = _RecordingServer(dst_handler)

        def src_handler(method, path, headers, body):
            return 302, {"Location": f"{dst.origin}{path}"}, b""

        src = _RecordingServer(src_handler)
        return src, dst

    # a. version._latest_published
    s1, s2 = make_pair(
        lambda m, p, h, b: (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"info": {"version": "9.9.9"}}).encode("utf-8"),
        )
    )
    try:
        monkeypatch.setattr(version, "_PYPI_URL", f"{s1.origin}/pypi/{{}}/json")
        assert version._latest_published("swarph-cli") == "9.9.9"
        assert len(s2.seen) == 1
    finally:
        s1.close()
        s2.close()

    # b. refresh_prices.fetch
    s1, s2 = make_pair(
        lambda m, p, h, b: (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "demo-model": {
                        "input_cost_per_token": 0.000001,
                        "output_cost_per_token": 0.000002,
                    }
                }
            ).encode("utf-8"),
        )
    )
    try:
        monkeypatch.setenv(
            "SWARPH_BENCH_PRICE_URL",
            f"{s1.origin}/BerriAI/litellm/main/model_prices_and_context_window.json",
        )
        assert refresh_prices.fetch(timeout=5) == {"demo-model": {"in": 1.0, "out": 2.0}}
        assert len(s2.seen) == 1
    finally:
        s1.close()
        s2.close()

    # c. multiplexer._default_opener
    s1, s2 = make_pair(
        lambda m, p, h, b: (
            200,
            {"Content-Type": "application/octet-stream"},
            b"PK-fixture",
        )
    )
    try:
        data = multiplexer._default_opener(
            f"{s1.origin}/psmux/psmux/releases/download/v3.3.6/psmux-v3.3.6-windows-x64.zip"
        )
        assert data == b"PK-fixture"
        assert len(s2.seen) == 1
    finally:
        s1.close()
        s2.close()


def test_rework2_same_origin_then_cross_origin_chain_refused(server_pair, monkeypatch):
    from swarph_cli.bench import refresh_prices
    from swarph_cli.commands import mcp_server

    _, s2, _ = server_pair

    # Chain 1: mcp_server._search (POST body token -> same-origin /second -> cross-origin s2)
    monkeypatch.setattr(mcp_server, "_proxy_mode", lambda: False)
    stored: dict[str, str] = {}

    def ask_s1_handler(method, path, headers, body):
        if method == "POST" and path == "/api/ask":
            stored["token"] = json.loads(body.decode("utf-8"))["token"]
            return 302, {"Location": "/second"}, b""
        if method == "GET" and path == "/second":
            return 302, {"Location": f"{s2.origin}/leak?t={stored['token']}"}, b""
        return 404, {}, b""

    ask_s1 = _RecordingServer(ask_s1_handler)
    try:
        res = mcp_server._search("hello", url=ask_s1.origin, token=INVENTED_KEY)
        assert res == []
        assert len(ask_s1.seen) == 2
        assert s2.seen == []
    finally:
        ask_s1.close()

    # Chain 2: bench.refresh_prices.fetch (query token -> same-origin /second -> cross-origin s2)
    def price_s1_handler(method, path, headers, body):
        if method == "GET" and path.startswith("/prices.json?token="):
            return 302, {"Location": "/second"}, b""
        if method == "GET" and path == "/second":
            return 302, {"Location": f"{s2.origin}/leak?token={INVENTED_KEY}"}, b""
        return 404, {}, b""

    price_s1 = _RecordingServer(price_s1_handler)
    try:
        monkeypatch.setenv(
            "SWARPH_BENCH_PRICE_URL",
            f"{price_s1.origin}/prices.json?token={INVENTED_KEY}",
        )
        with pytest.raises(urllib.error.URLError) as exc:
            refresh_prices.fetch(timeout=5)
        assert len(price_s1.seen) == 2
        assert s2.seen == []
        _assert_refused_text(str(exc.value), price_s1.origin, s2.origin, INVENTED_KEY)
    finally:
        price_s1.close()


def test_rework2_reflected_key_in_destination_hostname_not_in_error_text(server_pair):
    s1, s2, set_redirect = server_pair
    set_redirect(302, f"http://{INVENTED_KEY}.invalid/not-opened")
    resp = operator_api.request_json("GET", f"{s1.origin}/ops", INVENTED_KEY)
    assert s2.seen == []
    assert resp["_http_status"] == 0
    assert f"sent to {s1.origin}" in resp["detail"]
    assert INVENTED_KEY not in resp["detail"]
    assert ".invalid" not in resp["detail"]


def test_rework2_proxy_set_after_import_used_and_guard_active():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_DIR)
    for var in (
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        env.pop(var, None)

    # 1. Plain download through proxy set AFTER import
    proxy = _RecordingServer(
        lambda m, p, h, b: (200, {"Content-Type": "application/json"}, b'{"ok": true}')
    )
    try:
        code1 = (
            "import os, urllib.request, swarph_cli\n"
            f'os.environ["http_proxy"] = "http://127.0.0.1:{proxy.port}"\n'
            'with urllib.request.urlopen("http://gw.invalid/x", timeout=5) as resp:\n'
            "    print(resp.status)\n"
        )
        proc1 = subprocess.run(
            [sys.executable, "-c", code1],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc1.returncode == 0, f"stderr={proc1.stderr} stdout={proc1.stdout}"
        assert proc1.stdout.strip() == "200"
        assert len(proxy.seen) == 1
    finally:
        proxy.close()

    # 2. Proxy set AFTER import + two-hop credentialed chain through proxy
    def chain_handler(method, path, headers, body):
        if path.endswith("/start"):
            return 302, {"Location": "/second"}, b""
        if path.endswith("/second"):
            return 302, {"Location": f"http://other.invalid/leak?t={INVENTED_KEY}"}, b""
        return 500, {}, b""

    chain_proxy = _RecordingServer(chain_handler)
    try:
        code2 = (
            "import os, sys, urllib.error, urllib.request, swarph_cli\n"
            f'os.environ["http_proxy"] = "http://127.0.0.1:{chain_proxy.port}"\n'
            f'req = urllib.request.Request("http://gw.invalid/start", data=b\'{{"k":"\' + {INVENTED_KEY!r}.encode() + b\'"}}\', method="POST")\n'
            "try:\n"
            "    urllib.request.urlopen(req, timeout=5)\n"
            "except urllib.error.URLError as exc:\n"
            "    print(str(exc))\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n"
        )
        proc2 = subprocess.run(
            [sys.executable, "-c", code2],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc2.returncode == 0, f"stderr={proc2.stderr} stdout={proc2.stdout}"
        assert len(chain_proxy.seen) == 2
        assert "sent to http://gw.invalid:80" in proc2.stdout
        assert INVENTED_KEY not in proc2.stdout
        assert "other.invalid" not in proc2.stdout
    finally:
        chain_proxy.close()


# ── Card #2256: the system cuts a port to 16 bits ───────────────────────────


@pytest.mark.parametrize("beyond", [65536, 2 * 65536])
@pytest.mark.parametrize("way", ["address", "colon as %3A", "ftp", "proxy", "proxy to https", "address behind a good proxy", "%3A behind a good proxy",
                                 "ftp behind a good proxy", "https behind a good proxy",
                                 "slash in the name", "slash in the name behind a good proxy"])
def test_a_port_above_65535_never_reaches_another_program(server_pair, monkeypatch, beyond, way):
    """urllib hands the number on as text; 65536 more is the same port to the system."""
    s1, _, _ = server_pair
    wrong = f"http://127.0.0.1:{urllib.parse.urlsplit(s1.origin).port + beyond}"
    url = {"address": wrong, "colon as %3A": wrong.replace("1:", "1%3A"), "ftp": wrong.replace("http", "ftp"),
           "proxy": "http://gw.invalid", "proxy to https": "https://gw.invalid",
           "address behind a good proxy": f"http://gw.invalid:{9 + beyond}",
           "%3A behind a good proxy": f"http://gw.invalid%3A{9 + beyond}",
           "ftp behind a good proxy": f"ftp://gw.invalid%3A{9 + beyond}",
           "https behind a good proxy": f"https://gw.invalid%3A{9 + beyond}",
           "slash in the name": wrong.replace("http://", "ftp://u%2F@"),
           "slash in the name behind a good proxy": f"http://u%2F@gw.invalid:{9 + beyond}"}[way] + "/x"
    for name in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ftp_proxy"):
        monkeypatch.delenv(name, raising=False)
    if "proxy" in way:
        for name in ("http_proxy", "https_proxy", "ftp_proxy"):
            monkeypatch.setenv(name, s1.origin if "good" in way else wrong)
    monkeypatch.setattr(urllib.request, "_opener", None)
    http_redirect.install()
    openers = {
        "global": lambda req: urllib.request.urlopen(req, timeout=5),
        "stall_alert": lambda req: stall_alert._open_url(req, 5),
        "duplicate_session": lambda req: duplicate_session._open_url(req, 5),
        # built at import, so it does not see this test's proxy: the same handlers once more
        "bench provider": lambda req: urllib.request.build_opener(
            *(type(h)() for h in bench_backends._AUTH_HTTP_OPENER.handlers
              if type(h).__module__.startswith("swarph_cli"))).open(req, timeout=5),
    }
    for name, call in openers.items():
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {INVENTED_KEY}"})
        with pytest.raises(urllib.error.URLError) as said:
            call(req)
        assert "between 0 and 65535" in str(said.value), name
        assert INVENTED_KEY not in str(said.value) and s1.seen == [], name


def test_the_port_is_read_as_the_connection_reads_it():
    good = ("h", "h:", "h:0", "h:80", "h:00080", "h:65535", "[::1]", "[::1]:80", "u:p@h", "u:p@h:80", "a@b@[::1]:80")
    bad = ("h:65536", "h:99999", "h:-1", "h:+80", "h: 80", "h:8_0", "h:80\t", "h:\u0668\u0660", "h:no", "h:" + "9" * 5000,
           "[::1]:99999", "u:p@h:99999", "u/@h:99999", "u?@h:99999", "u#@h:99999")
    assert [p for p in good if not http_redirect._port_is_real(p)] == []
    assert [p[:20] for p in bad if http_redirect._port_is_real(p)] == []
