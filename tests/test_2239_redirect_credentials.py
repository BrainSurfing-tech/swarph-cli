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
from swarph_cli import duplicate_session, stall_alert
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
    assert src_origin in text, f"missing src origin {src_origin!r} in {text!r}"
    assert dst_origin in text, f"missing dst origin {dst_origin!r} in {text!r}"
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
    assert INVENTED_KEY not in str(exc.value)
    if not (code == 308 and sys.version_info < (3, 11)):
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
    code_gw = (
        "import urllib.error, urllib.request, sys\n"
        "import swarph_cli.gateway.server\n"
        "from swarph_cli.http_redirect import SameOriginRedirect\n"
        "assert urllib.request._opener is not None\n"
        "assert any(isinstance(h, SameOriginRedirect) for h in urllib.request._opener.handlers)\n"
        f"req = urllib.request.Request({(s1.origin + '/gw')!r}, headers={{'Authorization': 'Bearer ' + {INVENTED_KEY!r}}})\n"
        "try:\n"
        "    urllib.request.urlopen(req, timeout=5)\n"
        "except urllib.error.URLError as exc:\n"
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
    from swarph_cli.http_redirect import SameOriginRedirect, install

    s1, s2, set_redirect = server_pair
    prev_opener = urllib.request._opener
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
        install()
        opener = urllib.request._opener
        proxy_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        assert proxy_handlers, f"ProxyHandler missing from {opener.handlers!r}"
        assert proxy_handlers[0].proxies.get("http") == "http://127.0.0.1:9999"
        assert any(isinstance(h, SameOriginRedirect) for h in opener.handlers)
    finally:
        urllib.request.install_opener(prev_opener)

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
