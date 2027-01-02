"""Tests for Card #2225 — newcomer's first hour stumbling blocks
(points 3, 4, 5, 6, 7, 10, 12, 13, 14, 15, 17).
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from swarph_cli import main as cli_main
from swarph_cli.commands import brain_ask, daemon, join as join_mod, mesh, monitor, onboard, ratify
from swarph_cli.gateway_default import GatewayNotConfigured


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _stub_onboard_deps(
    monkeypatch,
    *,
    register_body=None,
    peers=None,
    sub_fn=None,
    stub_sub: bool = True,
):
    import swarph_shared

    if register_body is None:
        register_body = {
            "status": "registered",
            "name": "new-peer",
            "registered_at": "2026-12-30T00:00:00Z",
            "ratified": False,
            "registered_unratified": True,
        }
    if peers is None:
        peers = [{"name": "witness-one", "ratified": True}]

    def fake_post(url, body, token, *, method="POST"):
        return 200, dict(register_body)

    def fake_get(url, token):
        if url.endswith("/peers"):
            return 200, {"peers": peers}
        return 404, {"detail": "not found"}

    monkeypatch.setattr(onboard, "_post_json", fake_post)
    monkeypatch.setattr(onboard, "_get_json", fake_get)
    if stub_sub or sub_fn is not None:
        monkeypatch.setattr(
            swarph_shared,
            "verify_subscription_setup",
            sub_fn or (lambda: True),
            raising=False,
        )


# ── Point 3: first-peer mint home/out-of-band guidance ──────────────────────


def test_point_3_first_peer_mint_names_this_home_and_out_of_band_handoff(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    _stub_onboard_deps(
        monkeypatch,
        register_body={
            "status": "registered",
            "name": "first-cell",
            "registered_at": "2026-12-30T00:00:00Z",
            "ratified": False,
            "registered_unratified": True,
            "peer_token": "first-cell-fixture-secret",
            "token_status": "minted",
            "bootstrap_mint": True,
        },
        peers=[],
    )

    rc = onboard.run_onboard(
        ["first-cell", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(tmp_path / "state")]
    )
    assert rc == 0
    out = capsys.readouterr().out
    tok_path = tmp_path / ".config" / "swarph" / "first-cell.peer_token"
    assert tok_path.exists()
    assert f"once-only token captured → {tok_path} (mode 600)" in out
    assert f"saved in THIS home at {tok_path} (mode 600)" in out
    assert "out of band" in out
    assert "~/.config/swarph/first-cell.peer_token" in out
    assert "mode 600 inside a 0700 directory" in out


# ── Point 4: handshake send command uses real `swarph mesh send` ────────────


def test_point_4_handshake_uses_mesh_send_with_quoted_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")
    monkeypatch.delenv("SWARPH_WITNESS", raising=False)
    _stub_onboard_deps(monkeypatch)
    state_root = tmp_path / "state dir with spaces"

    rc = onboard.run_onboard(
        ["new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(state_root)]
    )
    assert rc == 0
    hs = state_root / "new-peer" / "new-peer-handshake.md"
    body = hs.read_text(encoding="utf-8")
    assert f"swarph mesh send <witness-peer> --as new-peer --gateway http://127.0.0.1:8788 --kind fyi --content-file '{hs}'" in body
    assert "--provider" not in body
    assert "$(<" not in body
    assert "DM SEMANTICS" in body
    assert "Framing-contagion" in body
    assert "Transparency-by-default" in body
    assert "Mesh-secrets out-of-band" in body


def test_point_4_handshake_names_configured_witness(monkeypatch, tmp_path):
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")
    monkeypatch.setenv("SWARPH_WITNESS", "wit-peer")
    _stub_onboard_deps(monkeypatch)
    state_root = tmp_path / "state"

    rc = onboard.run_onboard(
        ["new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(state_root)]
    )
    assert rc == 0
    hs = state_root / "new-peer" / "new-peer-handshake.md"
    body = hs.read_text(encoding="utf-8")
    assert f"swarph mesh send wit-peer --as new-peer --gateway http://127.0.0.1:8788 --kind fyi --content-file {shlex.quote(str(hs))}" in body


# ── Point 5: unratified capabilities explained on established & fresh mesh ──


def test_point_5_unratified_explains_what_works_now(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")
    # Established mesh (has a ratified peer)
    _stub_onboard_deps(monkeypatch, peers=[{"name": "existing-ratified", "ratified": True}])

    rc = onboard.run_onboard(
        ["new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(tmp_path / "state")]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "swarph mesh send" in out
    assert "swarph mesh inbox" in out
    assert "swarph mesh reply" in out
    assert "task_claim" in out
    assert "ratifying other peers require ratification" in out


# ── Points 6 & 10: live `swarph gateway serve` restart hint & real port log ─


def test_points_6_and_10_gateway_serve_prints_memory_hint_and_real_port(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    pytest.importorskip("rfc8785")

    port = _free_port()
    home = tmp_path / "home"
    home.mkdir()
    db_path = tmp_path / "mesh.db"
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("MESH_GATEWAY_TOKEN", "PORT")
    }
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

    proc = subprocess.Popen(
        [
            sys.executable, "-m", "swarph_cli", "gateway", "serve",
            "--host", "127.0.0.1", "--port", str(port), "--db", str(db_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        deadline = time.monotonic() + 15.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    ready = True
                    break
            except OSError:
                time.sleep(0.1)
        assert ready, f"gateway did not bind port {port}"
        time.sleep(0.2)
    finally:
        proc.terminate()
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate(timeout=5)

    combined = stdout + stderr
    assert "swarph gateway: minted a new MESH_GATEWAY_TOKEN" in stderr
    assert "keep it and do not give it to cells" in stderr
    assert "kept in memory only" in stderr
    assert "MESH_GATEWAY_TOKEN" in stderr
    assert "avoid --token on the command line" in stderr
    assert f"port={port}" in combined
    assert "port=8788" not in combined
    # Nothing storing the minted operator token was written under HOME
    minted_token = None
    for line in stderr.splitlines():
        if line.startswith("  ") and len(line.strip()) > 20:
            minted_token = line.strip()
            break
    assert minted_token is not None
    home_files = [p for p in home.rglob("*") if p.is_file()]
    assert not [p for p in home_files if "token" in p.name.lower()]
    for p in home_files:
        assert minted_token.encode() not in p.read_bytes()


# ── Point 7: `swarph mesh mint` fallback when server returns 404 on /whoami ─


def _run_mint_server(handler_cls):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}"


def _op_token_file(tmp_path: Path) -> Path:
    tf = tmp_path / "operator.token"
    tf.write_text("op-fixture-token\n", encoding="utf-8")
    tf.chmod(0o600)
    return tf


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_point_7_mint_fallback_succeeds_when_whoami_404_and_messages_200(tmp_path, capsys):
    minted = "peer-secret-fixture-value-123456"
    seen_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            seen_paths.append(self.path)
            if self.path == "/peers/register":
                body = json.dumps({"peer_token": minted, "token_status": "minted", "name": "alpha"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            seen_paths.append(self.path)
            if self.path == "/whoami":
                body = b'{"detail":"Not Found"}'
                self.send_response(404)
            elif self.path.startswith("/messages?to=alpha&limit=1"):
                assert self.headers.get("Authorization") == f"Bearer {minted}"
                body = b'{"messages":[]}'
                self.send_response(200)
            else:
                body = b"{}"
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server, thread, url = _run_mint_server(Handler)
    try:
        out_path = tmp_path / "alpha.peer_token"
        rc = mesh.run_mesh([
            "mint", "alpha", "--out", str(out_path),
            "--gateway", url, "--token-file", str(_op_token_file(tmp_path)),
        ])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    cap = capsys.readouterr()
    assert rc == 0
    assert out_path.read_text(encoding="utf-8") == minted + "\n"
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600
    assert f"wrote {out_path}" in cap.out
    assert "this server has no /whoami" in cap.out
    assert minted not in cap.out + cap.err
    assert "/whoami" in seen_paths
    assert any(p.startswith("/messages?to=alpha&limit=1") for p in seen_paths)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_point_7_mint_fallback_fails_when_whoami_404_and_messages_401(tmp_path, capsys):
    minted = "peer-secret-fixture-value-401"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps({"peer_token": minted, "token_status": "minted", "name": "beta"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            status = 404 if self.path == "/whoami" else 401
            body = b'{"detail":"err"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server, thread, url = _run_mint_server(Handler)
    try:
        out_path = tmp_path / "beta.peer_token"
        rc = mesh.run_mesh([
            "mint", "beta", "--out", str(out_path),
            "--gateway", url, "--token-file", str(_op_token_file(tmp_path)),
        ])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    cap = capsys.readouterr()
    assert rc == 1
    assert "fallback check returned HTTP 401" in cap.err
    assert minted not in cap.out + cap.err
    assert out_path.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_point_7_mint_non_404_whoami_failure_does_not_fall_back(tmp_path, capsys):
    minted = "peer-secret-fixture-value-500"
    get_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps({"peer_token": minted, "token_status": "minted", "name": "gamma"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            get_paths.append(self.path)
            body = b'{"detail":"boom"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server, thread, url = _run_mint_server(Handler)
    try:
        out_path = tmp_path / "gamma.peer_token"
        rc = mesh.run_mesh([
            "mint", "gamma", "--out", str(out_path),
            "--gateway", url, "--token-file", str(_op_token_file(tmp_path)),
        ])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    cap = capsys.readouterr()
    assert rc == 1
    assert "key generation could not be read" in cap.err
    assert "fallback" not in cap.err
    assert get_paths == ["/whoami"]
    assert minted not in cap.out + cap.err


# ── Point 12: join allows localhost only when all resolved IPs are loopback ─


def test_point_12_is_literal_loopback():
    assert join_mod._is_literal_loopback("127.0.0.1") is True
    assert join_mod._is_literal_loopback("::1") is True
    assert join_mod._is_literal_loopback("10.0.0.1") is False
    assert join_mod._is_literal_loopback("0.0.0.0") is False
    assert join_mod._is_literal_loopback("::ffff:127.0.0.1") is False
    assert join_mod._is_literal_loopback("::1%lo") is False
    assert join_mod._is_literal_loopback("localhost") is False


def test_point_12_localhost_allowed_when_loopback_and_refused_when_mixed_or_trailing_dot(monkeypatch):
    def fake_ok(host, port, type=0):
        assert host == "localhost"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_ok)
    url, transport = join_mod._gateway("http://localhost:8788", allow_unsafe=False)
    assert url.hostname == "localhost"
    assert transport == "loopback_http"

    # Mixed loopback + non-loopback -> refused
    def fake_mixed(host, port, type=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_mixed)
    with pytest.raises(join_mod.JoinError) as exc_info:
        join_mod._gateway("http://localhost:8788", allow_unsafe=False)
    assert exc_info.value.code == "unsafe_http"

    # Resolution failure -> refused
    def fake_fail(host, port, type=0):
        raise OSError("dns failure")

    monkeypatch.setattr(socket, "getaddrinfo", fake_fail)
    with pytest.raises(join_mod.JoinError) as exc_info:
        join_mod._gateway("http://localhost:8788", allow_unsafe=False)
    assert exc_info.value.code == "unsafe_http"

    # Trailing dot and alternate hostname -> never even resolve
    called = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: called.append(a))
    for bad in ("http://localhost.:8788", "http://localtest.me:8788"):
        with pytest.raises(join_mod.JoinError) as exc_info:
            join_mod._gateway(bad, allow_unsafe=False)
        assert exc_info.value.code == "unsafe_http"
    assert called == []


def test_point_12_request_reresolves_and_refuses_rebinding(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))],
    )
    url, transport = join_mod._gateway("http://localhost:8788", allow_unsafe=False)
    assert transport == "loopback_http"

    # Rebind to non-loopback right before dialing
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", port))],
    )
    with pytest.raises(join_mod.JoinError) as exc_info:
        join_mod._request(url, "GET", "/whoami", transport=transport)
    assert exc_info.value.code == "unsafe_http"


def test_point_12_request_falls_back_from_unreachable_ipv6_to_ipv4(monkeypatch):
    seen_host_header = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            seen_host_header.append(self.headers.get("Host"))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server, thread, _ = _run_mint_server(Handler)
    port = server.server_address[1]
    try:
        # Return ::1 first (fails to connect), then 127.0.0.1 (where server listens)
        def fake_getaddrinfo(host, p, family=0, type=0, proto=0, flags=0):
            if host == "localhost":
                return [
                    (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)),
                ]
            if host == "::1":
                return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", p, 0, 0))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, p))]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        real_create = socket.create_connection

        def selective_connect(address, timeout=None, source_address=None):
            if address[0] == "::1":
                raise ConnectionRefusedError("ipv6 not listening")
            return real_create(address, timeout, source_address)

        monkeypatch.setattr(socket, "create_connection", selective_connect)
        url, transport = join_mod._gateway(f"http://localhost:{port}", allow_unsafe=False)
        assert transport == "loopback_http"
        status, payload, _ = join_mod._request(url, "GET", "/whoami", transport=transport)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert status == 200
    assert payload == {"ok": True}
    assert seen_host_header == [f"localhost:{port}"]


# ── Point 13: handshake written in 0700 state dir at 0600, no symlink follow ─


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes and symlinks")
def test_point_13_handshake_in_state_dir_mode_0600_and_refuses_symlink(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")
    _stub_onboard_deps(monkeypatch)
    state_root = tmp_path / "state"
    tmp_dir_hs = Path(tempfile.gettempdir()) / "hs-peer-handshake.md"
    tmp_dir_hs.unlink(missing_ok=True)

    rc = onboard.run_onboard(
        ["hs-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(state_root)]
    )
    assert rc == 0
    assert not tmp_dir_hs.exists()
    peer_dir = state_root / "hs-peer"
    hs_path = peer_dir / "hs-peer-handshake.md"
    assert stat.S_IMODE(peer_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(hs_path.stat().st_mode) == 0o600
    out = capsys.readouterr().out
    assert f"[manual] handshake template at {hs_path}" in out

    # Symlink refusal
    target = tmp_path / "victim.txt"
    target.write_text("KEEP ME", encoding="utf-8")
    hs_path.unlink()
    hs_path.symlink_to(target)
    rc2 = onboard.run_onboard(
        ["hs-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(state_root)]
    )
    err2 = capsys.readouterr().err
    assert rc2 == 1
    assert "symlink" in err2.lower()
    assert target.read_text(encoding="utf-8") == "KEEP ME"


# ── Point 14: clean stderr + exit 2 (no traceback) for config/token errors ──


def test_point_14_no_tracebacks_on_missing_gateway_or_token(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("SWARPH_BRAIN_MCP", raising=False)
    monkeypatch.delenv("GBRAIN_MCP_URL", raising=False)
    monkeypatch.delenv("SWARPH_SELF", raising=False)

    # onboard missing token
    assert onboard.run_onboard(["new-peer", "--state-dir", str(tmp_path / "s")]) == 2
    err = capsys.readouterr().err
    assert "swarph onboard:" in err and "Traceback" not in err

    # onboard missing gateway
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "tok")
    assert onboard.run_onboard(["new-peer", "--state-dir", str(tmp_path / "s")]) == 2
    err = capsys.readouterr().err
    assert "swarph onboard:" in err and "Traceback" not in err

    # daemon missing gateway
    assert daemon.run_daemon(["--self", "new-peer", "--state-dir", str(tmp_path / "d")]) == 2
    err = capsys.readouterr().err
    assert "swarph daemon:" in err and "Traceback" not in err

    # daemon missing token
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    assert daemon.run_daemon(["--self", "new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(tmp_path / "d")]) == 2
    err = capsys.readouterr().err
    assert "swarph daemon:" in err and "Traceback" not in err

    # brain-ask missing endpoint
    assert brain_ask.run_brain_ask(["what is swarph"]) == 2
    err = capsys.readouterr().err
    assert "swarph brain-ask:" in err and "Traceback" not in err

    # ratify missing token
    assert ratify.run_ratify(["new-peer", "--witness-name", "wit-peer"]) == 2
    err = capsys.readouterr().err
    assert "swarph ratify:" in err and "Traceback" not in err

    # ratify missing gateway
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "tok")
    assert ratify.run_ratify(["new-peer", "--witness-name", "wit-peer"]) == 2
    err = capsys.readouterr().err
    assert "swarph ratify:" in err and "Traceback" not in err

    # main.main catches GatewayNotConfigured from any verb
    monkeypatch.setattr(cli_main, "_dispatch_verb", lambda _v, _a: (_ for _ in ()).throw(GatewayNotConfigured("no gateway set")))
    assert cli_main.main(["mesh", "peers"]) == 2
    err = capsys.readouterr().err
    assert "swarph: no gateway set" in err and "Traceback" not in err


# ── Point 15: calm non-alarming messages ────────────────────────────────────


def test_point_15_onboard_missing_credentials_in_empty_home_is_calm(
    monkeypatch, tmp_path, capsys
):
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")
    _stub_onboard_deps(monkeypatch, stub_sub=False)
    rc = onboard.run_onboard(
        ["new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(tmp_path / "state")]
    )
    cap = capsys.readouterr()
    assert rc == 0
    assert (
        "not configured (optional Claude CLI login not present — "
        "not needed for mesh messaging)"
    ) in cap.out
    assert "WARN" not in cap.err


def test_point_15_onboard_permissive_credentials_in_adversarial_home_warns(
    monkeypatch, tmp_path, capsys
):
    home = tmp_path / "subscription auth missing"
    (home / ".claude").mkdir(parents=True)
    creds = home / ".claude" / ".credentials.json"
    creds.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")
    if sys.platform != "win32":
        creds.chmod(0o644)
        _stub_onboard_deps(monkeypatch, stub_sub=False)
    else:
        def boom():
            raise RuntimeError("permissive .credentials.json mode 0644")

        _stub_onboard_deps(monkeypatch, sub_fn=boom)
    rc = onboard.run_onboard(
        ["new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(tmp_path / "state")]
    )
    cap = capsys.readouterr()
    assert rc == 0
    assert "WARN:" in cap.err
    assert ("0o644" in cap.err or "0644" in cap.err)
    assert "not configured" not in cap.out


def test_point_15_onboard_dangling_symlink_and_unexpected_error_warn(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "operator-fixture-tok")

    if sys.platform != "win32":
        link_home = tmp_path / "link-home"
        (link_home / ".claude").mkdir(parents=True)
        (link_home / ".claude" / ".credentials.json").symlink_to(
            link_home / "nonexistent"
        )
        monkeypatch.setenv("HOME", str(link_home))
        monkeypatch.setenv("USERPROFILE", str(link_home))

        def missing():
            raise RuntimeError("missing")

        _stub_onboard_deps(monkeypatch, sub_fn=missing)
        rc = onboard.run_onboard(
            ["new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(tmp_path / "state1")]
        )
        cap = capsys.readouterr()
        assert rc == 0
        assert "WARN:" in cap.err
        assert "not configured" not in cap.out

    empty_home = tmp_path / "empty-home-unexpected"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))

    def unexpected():
        raise ValueError("unexpected")

    _stub_onboard_deps(monkeypatch, sub_fn=unexpected)
    rc = onboard.run_onboard(
        ["new-peer", "--gateway", "http://127.0.0.1:8788", "--state-dir", str(tmp_path / "state2")]
    )
    cap = capsys.readouterr()
    assert rc == 0
    assert "WARN:" in cap.err
    assert "not configured" not in cap.out


def test_point_15_reply_and_monitor_status_are_calm(monkeypatch, tmp_path, capsys):
    # mesh reply on threadless DM
    monkeypatch.setenv("SWARPH_SELF", "me-peer")
    monkeypatch.setattr(mesh, "_resolve_token", lambda *_a, **_kw: "tok")
    monkeypatch.setattr(
        mesh,
        "_http_get_json",
        lambda *_a, **_kw: (200, {"messages": [{"id": 7, "from_node": "other", "thread_id": None}]}),
    )
    monkeypatch.setattr(mesh, "_post_json", lambda *_a, **_kw: (200, {"id": 8}))
    assert mesh.run_mesh(["reply", "7", "--content", "ok", "--gateway", "http://127.0.0.1:8788"]) == 0
    out = capsys.readouterr().out
    assert "(ordinary DM; no thread, closes no obligation)" in out
    assert "NOT IN A THREAD" not in out

    # monitor status supervision — all three answers
    state_dir = tmp_path / "mon"
    state_dir.mkdir()
    pidfile = state_dir / "monitor.pid"

    def _write_pid(supervisor=None):
        rec = {
            "pid": os.getpid(),
            "self": "me-peer",
            "sinks": ["pull"],
            "started_at": time.time(),
            "cmdline": mesh._proc_cmdline(os.getpid()),
        }
        if supervisor is not None:
            rec["supervisor"] = supervisor
        pidfile.write_text(json.dumps(rec), encoding="utf-8")

    # 1. Unit (derived from cgroup, and explicit pidfile claim)
    _write_pid()
    monkeypatch.setattr(
        monitor, "_read_cgroup",
        lambda _pid: "0::/system.slice/swarph-monitor@me-peer.service\n",
    )
    assert monitor.run_monitor(["status", "--state-dir", str(state_dir)]) in (0, 1)
    out = capsys.readouterr().out
    assert "  supervised by: systemd:swarph-monitor@me-peer (derived from cgroup)" in out
    assert "ORPHAN" not in out
    assert "NOTHING ON RECORD" not in out

    _write_pid(supervisor="task:Swarph me-peer")
    monkeypatch.setattr(monitor, "_read_cgroup", lambda _pid: None)
    assert monitor.run_monitor(["status", "--state-dir", str(state_dir)]) in (0, 1)
    out = capsys.readouterr().out
    assert "  supervised by: task:Swarph me-peer" in out
    assert "ORPHAN" not in out
    assert "NOTHING ON RECORD" not in out

    # 2. Manual (readable cgroup naming no supervising unit)
    _write_pid()
    for cgroup in (
        "0::/user.slice/user-1000.slice/session-3.scope\n",
        "0::/user.slice/user-1000.slice/user@1000.service\n",
    ):
        monkeypatch.setattr(monitor, "_read_cgroup", lambda _pid, cg=cgroup: cg)
        assert monitor.run_monitor(["status", "--state-dir", str(state_dir)]) in (0, 1)
        out = capsys.readouterr().out
        assert "  supervised by: none (started manually)" in out
        assert "ORPHAN" not in out
        assert "NOTHING ON RECORD" not in out
        assert "not recorded" not in out

    # 3. Unknown (unreadable None OR empty "" cgroup)
    for cgroup in (None, ""):
        monkeypatch.setattr(monitor, "_read_cgroup", lambda _pid, cg=cgroup: cg)
        assert monitor.run_monitor(["status", "--state-dir", str(state_dir)]) in (0, 1)
        out = capsys.readouterr().out
        assert "  supervised by: not recorded, could not be determined" in out
        assert "none (started manually)" not in out
        assert "ORPHAN" not in out
        assert "NOTHING ON RECORD" not in out


# ── Point 17: `swarph mesh send --help` lists valid kinds ───────────────────


def test_point_17_mesh_send_help_lists_kinds(capsys):
    with pytest.raises(SystemExit) as exc:
        mesh.run_mesh(["send", "--help"])
    assert exc.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "message kind: status, question, answer, unblock, or fyi" in out
