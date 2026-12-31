"""Card #2246: an unreachable gateway is said, not hidden.

Each test calls the real command. The sentence is one line on stderr, names
the place that was asked and the reason, and carries no key and no traceback.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

KEY = "invented-key-2246"
OTHER = "http://192.0.2.1/not-opened"


class _Redirect(BaseHTTPRequestHandler):
    def _send(self) -> None:
        self.send_response(302)
        self.send_header("Location", OTHER)
        self.end_headers()

    do_GET = do_POST = do_PATCH = _send

    def log_message(self, fmt: str, *args) -> None:
        return


@pytest.fixture()
def redirect_origin():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _closed_port() -> str:
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _assert_said(stderr: str, stdout: str, place: str, reason_bit: str | None = None) -> None:
    lines = [line for line in stderr.splitlines() if line.strip()]
    assert lines, stderr
    assert "Traceback" not in stderr and "Traceback" not in stdout
    assert KEY not in stderr and KEY not in stdout
    assert OTHER not in stderr and "192.0.2.1" not in stderr
    said = [line for line in lines if place in line]
    assert len(said) == 1, stderr
    assert said[0].split(place, 1)[1].strip(), said[0]
    if reason_bit:
        bits = (reason_bit,) if isinstance(reason_bit, str) else reason_bit
        assert any(bit in said[0] for bit in bits), said[0]


def test_swarph_me_says_when_the_gateway_does_not(tmp_path, monkeypatch, capsys, redirect_origin):
    from swarph_cli.operator.cli import main
    from swarph_cli.operator.config import save_config

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    cases = (
        (_closed_port(), None),
        ("http://no-such-host.invalid:9", None),
        (redirect_origin, "redirect to another origin refused"),
    )
    for gateway, reason_bit in cases:
        token = tmp_path / "op.peer_token"
        token.write_text(KEY + "\n", encoding="utf-8")
        cfg = tmp_path / "operator.json"
        save_config(
            identity="op", gateway=gateway, token_file=str(token), path=cfg,
        )
        rc = main(["--config", str(cfg), "channels"])
        err = capsys.readouterr()
        assert rc == 1
        _assert_said(err.err, err.out, _host(gateway), reason_bit)


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.port is not None:
        return f"{parts.scheme}://{parts.hostname}:{parts.port}"
    return f"{parts.scheme}://{parts.hostname}"


def test_onboard_says_when_the_gateway_does_not(tmp_path, monkeypatch, capsys, redirect_origin):
    from swarph_cli.commands.onboard import run_onboard

    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    token = tmp_path / "operator.token"
    token.write_text(KEY + "\n", encoding="utf-8")
    cases = (
        (_closed_port(), None),
        ("http://no-such-host.invalid:9", None),
        (redirect_origin, "redirect to another origin refused"),
    )
    for gateway, reason_bit in cases:
        rc = run_onboard([
            "alice", "--gateway", gateway, "--token-file", str(token),
        ])
        err = capsys.readouterr()
        assert rc != 0
        _assert_said(err.err, err.out, _host(gateway), reason_bit)


def test_price_list_says_when_the_source_does_not(tmp_path, monkeypatch, capsys, redirect_origin):
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench

    cache = tmp_path / "missing-prices.json"
    monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(cache))
    monkeypatch.setattr(prices_mod, "_MAP", None)
    cases = (
        (_closed_port(), None, []),
        ("http://no-such-host.invalid:9", None, []),
        (redirect_origin + "/prices.json?token=" + KEY, "redirect to another origin refused", ["--refresh"]),
    )
    for url, reason_bit, extra in cases:
        monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", url)
        prices_mod._MAP = None
        prices_mod._reach_problem = None
        rc = run_bench(["prices", *extra])
        err = capsys.readouterr()
        assert rc != 0
        place = _host(url.split("?", 1)[0])
        _assert_said(err.err, err.out, place, reason_bit)
        assert "token=" not in err.err


def test_swarph_me_answer_stays_zero(tmp_path, monkeypatch, capsys):
    """An HTTP answer is not an unreachable gateway."""
    from swarph_cli.operator.cli import main
    from swarph_cli.operator.config import save_config

    class _Ok(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"channels": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.delenv("SWARPH_SELF", raising=False)
        token = tmp_path / "op.peer_token"
        token.write_text(KEY + "\n", encoding="utf-8")
        cfg = tmp_path / "operator.json"
        save_config(identity="op", gateway=gateway, token_file=str(token), path=cfg)
        rc = main(["--config", str(cfg), "channels"])
        err = capsys.readouterr()
        assert rc == 0
        assert "swarph-me: " not in err.err
        assert KEY not in err.out and KEY not in err.err
    finally:
        server.shutdown()
        server.server_close()


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _me(tmp_path, gateway, argv):
    from swarph_cli.operator.cli import main
    from swarph_cli.operator.config import save_config

    token = tmp_path / "op.peer_token"
    token.write_text(KEY + "\n", encoding="utf-8")
    cfg = tmp_path / "operator.json"
    save_config(identity="op", gateway=gateway, token_file=str(token), path=cfg)
    return main(["--config", str(cfg), *argv])


class _JsonStatus(BaseHTTPRequestHandler):
    code = 200
    body = {}

    def _send(self):
        raw = json.dumps(type(self).body).encode()
        self.send_response(type(self).code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PATCH = _send

    def log_message(self, fmt: str, *args) -> None:
        return


def test_unreachable_is_our_mark_not_a_server_field(tmp_path, monkeypatch, capsys):
    """A server's ``_http_status: 0`` is not our unreachable mark."""
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    _JsonStatus.code = 200
    _JsonStatus.body = {
        "channels": [], "_http_status": 0, "detail": "CANARY_200_WORD",
    }
    server = _serve(_JsonStatus)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc == 0
        assert "CANARY_200_WORD" not in err.err
        assert "swarph-me: " not in err.err
    finally:
        server.shutdown()
        server.server_close()

    _JsonStatus.code = 500
    _JsonStatus.body = {"_http_status": 0, "detail": "CANARY_SERVER_ANSWER_WORD"}
    server = _serve(_JsonStatus)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc == 1
        assert "500" in err.err
        assert "CANARY_SERVER_ANSWER_WORD" not in err.err
        assert "CANARY_SERVER_ANSWER_WORD" not in err.out
        assert "Traceback" not in err.err
    finally:
        server.shutdown()
        server.server_close()


def _garbage(payload: bytes):
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    port = sock.getsockname()[1]

    def loop():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(2)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                if payload:
                    conn.sendall(payload)
            except OSError:
                pass
            finally:
                conn.close()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return sock, f"http://127.0.0.1:{port}"


def test_every_broken_connection_is_said(tmp_path, monkeypatch, capsys):
    """Garbage, a hang-up, and a time-out are one sentence and a non-zero code."""
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench
    from swarph_cli.commands.onboard import run_onboard

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    # The same bytes are a bad status line, a hang-up, or "cannot be reached",
    # depending on the OS. Each of those is our sentence. The raw line is not.
    ours = ("the answer was not HTTP", "the connection closed", "cannot be reached")
    sock, gateway = _garbage(b"CANARY_GARBAGE_STATUS\r\n\r\n")
    try:
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc == 1
        _assert_said(err.err, err.out, _host(gateway), ours)
        assert "CANARY_GARBAGE_STATUS" not in err.err + err.out

        token = tmp_path / "operator.token"
        token.write_text(KEY + "\n", encoding="utf-8")
        rc = run_onboard(["alice", "--gateway", gateway, "--token-file", str(token)])
        err = capsys.readouterr()
        assert rc != 0
        _assert_said(err.err, err.out, _host(gateway), ours)
        assert "CANARY_GARBAGE_STATUS" not in err.err + err.out

        monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(tmp_path / "no-prices.json"))
        monkeypatch.setattr(prices_mod, "_MAP", None)
        monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", gateway + "/prices.json")
        prices_mod._reach_problem = None
        rc = run_bench(["prices"])
        err = capsys.readouterr()
        assert rc != 0
        _assert_said(err.err, err.out, _host(gateway), ours)
        assert "CANARY_GARBAGE_STATUS" not in err.err + err.out
    finally:
        sock.close()


class _CardThenRefuse(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/board/cards/"):
            raw = json.dumps(
                {"id": 1, "thread_uuid": "abc", "assignee": "bob"}
            ).encode()
            self.send_response(200)
        else:
            raw = json.dumps({"detail": "CANARY_SERVER_ANSWER_WORD"}).encode()
            self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        raw = json.dumps({"detail": "CANARY_SERVER_ANSWER_WORD"}).encode()
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_PATCH = do_POST

    def log_message(self, fmt: str, *args) -> None:
        return


def test_a_refusal_is_said_and_a_missing_card_keeps_its_words(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    note = tmp_path / "note.txt"
    note.write_text("hello\n", encoding="utf-8")
    server = _serve(_CardThenRefuse)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        place = _host(gateway)
        for argv in (
            ["channels"],
            ["leave", "general"],
            ["cardsay", "1", "--content-file", str(note)],
        ):
            rc = _me(tmp_path, gateway, argv)
            err = capsys.readouterr()
            assert rc == 1
            _assert_said(err.err, err.out, place, "401 check the token and what this name may read")
            assert "CANARY_SERVER_ANSWER_WORD" not in err.err + err.out
            assert "posted #None" not in err.out
    finally:
        server.shutdown()
        server.server_close()

    _JsonStatus.code = 404
    _JsonStatus.body = {"detail": "no such card"}
    server = _serve(_JsonStatus)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        rc = _me(tmp_path, gateway, ["show", "1"])
        err = capsys.readouterr()
        assert rc == 1
        assert "no such card" in err.out
        assert "no such card" not in err.err
        assert "Traceback" not in err.err
    finally:
        server.shutdown()
        server.server_close()


def test_impossible_port_and_ipv6_keep_their_shape(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    rc = _me(tmp_path, "http://127.0.0.1:99999", ["channels"])
    err = capsys.readouterr()
    assert rc == 1
    _assert_said(err.err, err.out, "http://127.0.0.1:99999")
    assert "Port out of range" not in err.err

    rc = _me(tmp_path, "http://[::1]:9", ["channels"])
    err = capsys.readouterr()
    assert rc == 1
    _assert_said(err.err, err.out, "http://[::1]:9")
