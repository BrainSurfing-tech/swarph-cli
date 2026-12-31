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


def _assert_said(stderr: str, stdout: str, place: str, reason_bit: str) -> None:
    lines = [line for line in stderr.splitlines() if line.strip()]
    assert lines, stderr
    assert "Traceback" not in stderr
    assert KEY not in stderr and KEY not in stdout
    assert OTHER not in stderr and "192.0.2.1" not in stderr
    said = [line for line in lines if place in line and reason_bit in line]
    assert len(said) == 1, stderr
    assert "\n" not in said[0]


def test_swarph_me_says_when_the_gateway_does_not(tmp_path, monkeypatch, capsys, redirect_origin):
    from swarph_cli.operator.cli import main
    from swarph_cli.operator.config import save_config

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    cases = (
        (_closed_port(), "Connection refused"),
        ("http://no-such-host.invalid:9", "not known"),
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
        (_closed_port(), "Connection refused"),
        ("http://no-such-host.invalid:9", "not known"),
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
        (_closed_port(), "Connection refused", []),
        ("http://no-such-host.invalid:9", "not known", []),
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
