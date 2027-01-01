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


def _read_posted(handler: BaseHTTPRequestHandler) -> None:
    """The body of a POST is read before the stand-in writes an answer."""
    length = int(handler.headers.get("Content-Length") or 0)
    if length > 0:
        handler.rfile.read(length)


class _Redirect(BaseHTTPRequestHandler):
    def _send(self) -> None:
        _read_posted(self)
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
            _read_posted(self)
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
        _read_posted(self)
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


def _take_request(conn) -> None:
    """Headers through the blank line, then Content-Length bytes, then return.

    One ``recv`` answers before a POST body that arrives in a later packet,
    and the client then sees a closed connection instead of the bytes we send.
    """
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return
        buf += chunk
        if len(buf) > 65536:
            return
    head, rest = buf.split(b"\r\n\r\n", 1)
    need = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.lower() == b"content-length":
            token = value.strip()
            if token.isascii() and token.isdigit():
                need = int(token)
            break
    if need > 1_000_000:
        need = 1_000_000
    while len(rest) < need:
        chunk = conn.recv(4096)
        if not chunk:
            return
        rest += chunk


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
                    _take_request(conn)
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
    ours = (
        "the answer was not HTTP",
        "the connection closed",
        "cannot be reached",
        "the connection failed",
    )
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
        _read_posted(self)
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
        _read_posted(self)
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


WORD = "ZXQJ9WORD"


def _verbs(note: str) -> list[list[str]]:
    """The eighteen swarph-me verbs that reach the gateway, with arguments."""
    return [
        ["channels"],
        ["join", "general"],
        ["leave", "general"],
        ["who", "general"],
        ["read", "general"],
        ["say", "general", "--content-file", note],
        ["unread"],
        ["cards"],
        ["show", "1"],
        ["thread", "1"],
        ["move", "1", "ready"],
        ["assign", "1", "bob"],
        ["claim", "1"],
        ["ready", "1"],
        ["cardsay", "1", "--content-file", note],
        ["due", "7", "2026-06-01"],
        ["sched"],
        ["schedule", "nightly", "0 6 * * 1", "bob", "--content-file", note],
    ]


def _count_calls(monkeypatch):
    import swarph_cli.operator.api as api
    real = api.request_json
    seen = {"n": 0}

    def wrapped(*args, **kwargs):
        seen["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(api, "request_json", wrapped)
    return seen


class _Table(BaseHTTPRequestHandler):
    """One server for the whole table. The test sets the class fields."""

    status = 500
    reason = WORD
    raw = b"{}"
    location = None
    mode = "full"  # full | short | drop

    def _send(self):
        _read_posted(self)
        if type(self).mode == "drop":
            return
        reason = type(self).reason
        raw = type(self).raw
        self.send_response(type(self).status, reason)
        self.send_header("X-Canary", WORD)
        self.send_header("Content-Type", "application/octet-stream")
        if type(self).location:
            self.send_header("Location", type(self).location)
        if type(self).mode == "short":
            self.send_header("Content-Length", "80")
            self.end_headers()
            self.wfile.write(raw[:2] if raw else b"x")
            return
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PATCH = _send

    def log_message(self, fmt: str, *args) -> None:
        return


def _quiet(rc: int, err, word: str, label: str, calls: dict) -> None:
    assert rc != 0, (label, rc, err.out, err.err)
    assert calls["n"] >= 1, (label, "went round the function")
    assert word not in err.err, (label, err.err)
    assert "Traceback" not in err.err and "Traceback" not in err.out
    assert (err.out + err.err).strip(), label
    assert KEY not in err.err and KEY not in err.out


def _run_surface(
    tmp_path, monkeypatch, capsys, gateway: str, argv_note: str, calls: dict,
    *, sentence: str | None = None, state=None,
):
    """One pass of the eighteen verbs, onboard, and both price commands."""
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench
    from swarph_cli.commands.onboard import run_onboard

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    note = tmp_path / "note.txt"
    note.write_text("hello\n", encoding="utf-8")
    for argv in _verbs(str(note)):
        calls["n"] = 0
        rc = _me(tmp_path, gateway, argv)
        caught = capsys.readouterr()
        _quiet(rc, caught, WORD, " ".join(argv), calls)
        if _Table.status not in (400, 404, 409, 422):
            assert WORD not in caught.out, argv
        if sentence:
            blob = caught.err + caught.out
            assert sentence in caught.err, (argv, caught.err, caught.out)
            assert "#None" not in caught.out
            assert "not a usable address" not in caught.err
            assert "RecursionError" not in blob and "ValueError" not in blob
            assert "Traceback" not in blob
    token = tmp_path / "operator.token"
    token.write_text(KEY + "\n", encoding="utf-8")
    calls["n"] = 0
    onboard_argv = ["alice", "--gateway", gateway, "--token-file", str(token)]
    if state is not None:
        onboard_argv.extend(["--state-dir", str(state)])
    rc = run_onboard(onboard_argv)
    caught = capsys.readouterr()
    _quiet(rc, caught, WORD, "onboard", calls)
    if _Table.status not in (400, 404, 409, 422):
        assert WORD not in caught.out
    if sentence:
        assert sentence in caught.err, ("onboard", caught.err, caught.out)
        assert "registered_unratified=true" not in caught.out
        assert "ok (registered" not in caught.out
        assert "#None" not in caught.out
        if state is not None:
            assert not (state / "alice").exists()
    cache = tmp_path / "no-table.json"
    monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(cache))
    monkeypatch.setattr(prices_mod, "_MAP", None)
    monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", gateway + "/prices.json")
    for extra in ([], ["--refresh"]):
        calls["n"] = 0
        prices_mod._MAP = None
        prices_mod._reach_problem = None
        if cache.exists():
            cache.unlink()
        rc = run_bench(["prices", *extra])
        caught = capsys.readouterr()
        _quiet(rc, caught, WORD, "prices " + " ".join(extra), calls)
        if _Table.status not in (400, 404, 409, 422):
            assert WORD not in caught.out
        if sentence:
            assert sentence in caught.err, ("prices", extra, caught.err, caught.out)
            assert "not a usable address" not in caught.err


def test_every_status_and_every_verb_keeps_the_server_quiet(tmp_path, monkeypatch, capsys):
    """300 through 599, on every verb that asks the gateway.

    The invented word sits in the body, the header and the reason phrase.
    A verb that does not call the one function, or that copies a server
    word onto stderr, is red.
    """
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    calls = _count_calls(monkeypatch)
    _Table.mode = "full"
    _Table.location = None
    _Table.reason = WORD
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        body = json.dumps({"detail": WORD}).encode()
        for status in range(300, 600):
            _Table.status = status
            _Table.raw = body
            _run_surface(tmp_path, monkeypatch, capsys, gateway, "", calls)
    finally:
        server.shutdown()
        server.server_close()


def test_unusable_answers_and_broken_refusals_are_named(tmp_path, monkeypatch, capsys):
    """A 2xx that is not an object, and a refusal whose body cannot
    be read, are still that outcome. The server's word is not on stderr."""
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    calls = _count_calls(monkeypatch)
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        cases = (
            (200, b"<html>" + WORD.encode() + b"</html>", "full", "the answer was not usable"),
            (200, b"\xff\xfe" + WORD.encode(), "full", "the answer was not usable"),
            (200, b"null", "full", "the answer was not usable"),
            (200, b'"' + WORD.encode() + b'"', "full", "the answer was not usable"),
            (200, WORD.encode(), "short", "the answer was not usable"),
            (403, b"\xff\xfe" + WORD.encode(), "full", "403"),
            (403, WORD.encode(), "short", "403"),
        )
        for status, raw, mode, bit in cases:
            _Table.status = status
            _Table.raw = raw
            _Table.mode = mode
            _Table.location = None
            _Table.reason = WORD
            calls["n"] = 0
            rc = _me(tmp_path, gateway, ["channels"])
            err = capsys.readouterr()
            _quiet(rc, err, WORD, f"{status} {mode}", calls)
            assert bit in err.err, (status, mode, err.err)
            assert WORD not in err.out
    finally:
        server.shutdown()
        server.server_close()


def test_the_four_statuses_keep_their_words_on_stdout(tmp_path, monkeypatch, capsys):
    """400, 404, 409 and 422: one stdout line, controls removed, code 1.
    A list is one line too. The word is not on stderr."""
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    calls = _count_calls(monkeypatch)
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        _Table.mode = "full"
        _Table.location = None
        _Table.reason = WORD
        for status in (400, 404, 409, 422):
            _Table.status = status
            _Table.raw = json.dumps({"detail": "no\u001bsuch"}).encode()
            calls["n"] = 0
            rc = _me(tmp_path, gateway, ["show", "1"])
            err = capsys.readouterr()
            _quiet(rc, err, WORD, str(status), calls)
            assert "nosuch" in err.out
            assert "\u001b" not in err.out
            assert "nosuch" not in err.err
            assert "refused:" not in err.out
        _Table.status = 404
        _Table.raw = json.dumps(["left", WORD, "right"]).encode()
        calls["n"] = 0
        rc = _me(tmp_path, gateway, ["show", "1"])
        err = capsys.readouterr()
        _quiet(rc, err, WORD, "404 list", calls)
        assert err.out.strip() == f"left {WORD} right"
        assert WORD not in err.err
    finally:
        server.shutdown()
        server.server_close()


def test_redirects_that_are_not_followed_keep_the_number(tmp_path, monkeypatch, capsys):
    """302 with no Location, and 304, are refusals with the number.
    An unknown-scheme Location is another origin: the redirect sentence,
    and not the Location."""
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    calls = _count_calls(monkeypatch)
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        _Table.mode = "full"
        _Table.reason = WORD
        _Table.raw = json.dumps({"detail": WORD}).encode()
        _Table.location = None
        for status in (302, 304):
            _Table.status = status
            calls["n"] = 0
            rc = _me(tmp_path, gateway, ["channels"])
            err = capsys.readouterr()
            _quiet(rc, err, WORD, str(status), calls)
            assert str(status) in err.err
            assert WORD not in err.out
        _Table.status = 302
        _Table.location = "zzz://192.0.2.99/" + WORD
        calls["n"] = 0
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        _quiet(rc, err, WORD, "unknown scheme", calls)
        assert "redirect to another origin refused" in err.err
        assert "192.0.2.99" not in err.err
        assert WORD not in err.out
    finally:
        server.shutdown()
        server.server_close()


def test_a_hangup_is_the_connection_closed(tmp_path, monkeypatch, capsys):
    """The peer accepts and then hangs up. That is not a bad status line."""
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    sock, gateway = _garbage(b"")
    try:
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc == 1
        _assert_said(err.err, err.out, _host(gateway), "the connection closed")
        assert "the answer was not HTTP" not in err.err
    finally:
        sock.close()


def test_a_good_answer_keeps_a_forged_status_field(tmp_path, monkeypatch, capsys):
    """HTTP 200 whose body says ``_http_status`` 401 is an answer. Code 0."""
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    calls = _count_calls(monkeypatch)
    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "OK"
    _Table.status = 200
    _Table.raw = json.dumps({
        "_http_status": 401,
        "channels": [],
        "members": [],
        "messages": [],
        "cards": [],
        "events": [],
        "id": 7,
        "thread_uuid": "abc",
        "assignee": "bob",
        "stage": "ready",
        "title": "t",
        "channel": "general",
        "peer": "op",
        "wake_policy": "all",
    }).encode()
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        note = tmp_path / "note.txt"
        note.write_text("hello\n", encoding="utf-8")
        for argv in _verbs(str(note)):
            calls["n"] = 0
            rc = _me(tmp_path, gateway, argv)
            err = capsys.readouterr()
            assert rc == 0, (argv, rc, err.out, err.err)
            assert calls["n"] >= 1, argv
            assert "swarph-me:" not in err.err
            assert "Traceback" not in err.err
            assert WORD not in err.err
    finally:
        server.shutdown()
        server.server_close()


def test_prices_without_a_table_are_not_zero(tmp_path, monkeypatch, capsys):
    """No table and no source: code not 0, and the address is not echoed
    when the scheme itself is refused."""
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench

    cache = tmp_path / "missing.json"
    monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(cache))
    monkeypatch.setattr(prices_mod, "_MAP", None)
    monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", "ftp://127.0.0.1/prices.json?" + WORD)
    prices_mod._reach_problem = None
    rc = run_bench(["prices"])
    err = capsys.readouterr()
    assert rc != 0
    assert "not a usable address" in err.err
    assert WORD not in err.err and "ftp://" not in err.err
    assert "Traceback" not in err.err


_UNUSABLE = "the answer was not usable"


def test_no_body_list_null_brackets_and_a_long_number_are_not_usable(
    tmp_path, monkeypatch, capsys,
):
    """200 and 204 with no body, a list, null, 200000 brackets, 6000 digits.

    Each of these is the unusable sentence on every verb, onboard, and
    prices. A 204 that carries an object is the same sentence, and it does
    not format as a move.
    """
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    calls = _count_calls(monkeypatch)
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        _Table.mode = "full"
        _Table.location = None
        _Table.reason = "OK"
        rows = (
            (200, b"", "empty-200"),
            (204, b"", "empty-204"),
            (200, b"[]", "list"),
            (200, b"null", "null"),
            (204, json.dumps({
                "id": 1, "stage": "ready", "registered_unratified": True,
            }).encode(), "object-204"),
            (200, b"[" * 200_000, "brackets"),
            (200, b"9" * 6000, "digits"),
        )
        for status, raw, label in rows:
            _Table.status = status
            _Table.raw = raw
            _run_surface(
                tmp_path, monkeypatch, capsys, gateway, label, calls,
                sentence=_UNUSABLE, state=tmp_path / label,
            )
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_protocol_is_the_connection_failed(tmp_path, monkeypatch, capsys):
    """Status line HTTP/SERVER-X is the catch-all, before any answer."""
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench
    from swarph_cli.commands.onboard import run_onboard

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    payload = b"HTTP/SERVER-X 200 OK\r\nContent-Length: 2\r\n\r\n{}"
    sock, gateway = _garbage(payload)
    try:
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc != 0
        _assert_said(err.err, err.out, _host(gateway), "the connection failed")
        assert "SERVER-X" not in err.err + err.out
        assert "UnknownProtocol" not in err.err

        token = tmp_path / "operator.token"
        token.write_text(KEY + "\n", encoding="utf-8")
        state = tmp_path / "srv-state"
        rc = run_onboard([
            "alice", "--gateway", gateway, "--token-file", str(token),
            "--state-dir", str(state),
        ])
        err = capsys.readouterr()
        assert rc != 0
        _assert_said(err.err, err.out, _host(gateway), "the connection failed")
        assert "SERVER-X" not in err.err + err.out
        assert "registered_unratified=true" not in err.out
        assert not (state / "alice").exists()

        cache = tmp_path / "no-table.json"
        monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(cache))
        monkeypatch.setattr(prices_mod, "_MAP", None)
        monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", gateway + "/prices.json")
        prices_mod._reach_problem = None
        rc = run_bench(["prices"])
        err = capsys.readouterr()
        assert rc != 0
        _assert_said(err.err, err.out, _host(gateway), "the connection failed")
        assert "SERVER-X" not in err.err + err.out
        assert "not a usable address" not in err.err
    finally:
        sock.close()


def test_shown_words_drop_controls_surrogates_and_the_price_key(
    tmp_path, monkeypatch, capsys,
):
    """404 words lose Cc, Cs, and a key that rode in on the price address."""
    import io
    import sys
    import unicodedata
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    controls = "".join(chr(n) for n in range(0x80, 0xA0))
    detail = "keep" + controls + "\ud800" + "word"
    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "missing"
    _Table.status = 404
    _Table.raw = json.dumps({"detail": detail}).encode()
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        rc = _me(tmp_path, gateway, ["show", "1"])
        err = capsys.readouterr()
        assert rc != 0
        assert err.out.strip() == "keepword"
        assert "\ud800" not in err.out and "\u009b" not in err.out
        assert all(
            unicodedata.category(ch) not in ("Cc", "Cs") for ch in err.out.strip()
        )
        assert "Traceback" not in err.err + err.out

        _Table.raw = json.dumps({"detail": f"missing {KEY} item"}).encode()
        cache = tmp_path / "prices.json"
        monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(cache))
        monkeypatch.setattr(prices_mod, "_MAP", None)
        monkeypatch.setenv(
            "SWARPH_BENCH_PRICE_URL",
            gateway + "/prices.json?token=" + KEY,
        )
        prices_mod._reach_problem = None
        rc = run_bench(["prices"])
        err = capsys.readouterr()
        assert rc != 0
        assert KEY not in err.out and KEY not in err.err
        assert "missing" in err.out and "item" in err.out
        assert "Traceback" not in err.err
        from swarph_cli.operator.api import _one_line, _secrets_of
        carried = _secrets_of(f"http://userpart:{KEY}@127.0.0.1/prices.json", "")
        assert "userpart" in carried and KEY in carried
        assert _one_line(f"missing {KEY} item", carried) == "missing item"

        _Table.raw = json.dumps({"detail": "caf\u00e9"}).encode()
        buf = io.BytesIO()
        ascii_out = io.TextIOWrapper(buf, encoding="ascii", errors="strict")
        monkeypatch.setattr(sys, "stdout", ascii_out)
        rc = _me(tmp_path, gateway, ["show", "1"])
        ascii_out.flush()
        shown = buf.getvalue().decode("ascii")
        err = capsys.readouterr()
        assert rc != 0
        assert "caf" in shown
        assert "Traceback" not in err.err
    finally:
        server.shutdown()
        server.server_close()


def test_an_invented_exception_in_the_block_is_the_sentence(
    tmp_path, monkeypatch, capsys,
):
    """An exception of our own invention, raised in the parse, is the sentence."""
    import swarph_cli.operator.api as api

    class _Invented(Exception):
        pass

    real_loads = api.json.loads

    def _boom(text, *args, **kwargs):
        if text == '{"channels": []}':
            raise _Invented(WORD)
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(api.json, "loads", _boom)
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "OK"
    _Table.status = 200
    _Table.raw = b'{"channels": []}'
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc != 0
        _assert_said(err.err, err.out, _host(gateway), _UNUSABLE)
        assert WORD not in err.err + err.out
        assert "_Invented" not in err.err + err.out
    finally:
        server.shutdown()
        server.server_close()


def test_a_list_is_an_answer_only_when_the_call_names_it(tmp_path, monkeypatch, capsys):
    """shape='list' opts in. The verbs do not, so a list stays unusable."""
    from swarph_cli.operator.api import _Refusal, request_json

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    calls = _count_calls(monkeypatch)
    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "OK"
    _Table.status = 200
    _Table.raw = b"[1, 2]"
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        calls["n"] = 0
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        _quiet(rc, err, WORD, "channels list", calls)
        assert _UNUSABLE in err.err

        opted = request_json("GET", gateway + "/channels", KEY, shape="list")
        assert opted == [1, 2]
        refused = request_json("GET", gateway + "/channels", KEY)
        assert isinstance(refused, _Refusal)
        assert refused.sentence == _UNUSABLE
    finally:
        server.shutdown()
        server.server_close()


def test_unparsed_ipv6_is_a_sentence(tmp_path, monkeypatch, capsys):
    """http://[::1 is an address nobody can use. The catch-all owns it."""
    from swarph_cli.commands.onboard import run_onboard

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    rc = _me(tmp_path, "http://[::1", ["channels"])
    err = capsys.readouterr()
    assert rc != 0
    _assert_said(err.err, err.out, "the gateway", "the connection failed")
    assert "Invalid IPv6" not in err.err + err.out
    assert "Traceback" not in err.err

    token = tmp_path / "operator.token"
    token.write_text(KEY + "\n", encoding="utf-8")
    state = tmp_path / "ipv6-state"
    rc = run_onboard([
        "alice", "--gateway", "http://[::1", "--token-file", str(token),
        "--state-dir", str(state),
    ])
    err = capsys.readouterr()
    assert rc != 0
    _assert_said(err.err, err.out, "the gateway", "the connection failed")
    assert "Invalid IPv6" not in err.err + err.out
    assert "registered_unratified=true" not in err.out
    assert not (state / "alice").exists()

def test_register_needs_the_promise_and_a_real_object_still_registers(
    tmp_path, monkeypatch, capsys,
):
    """200 {} does not register. 201 with the promised field does."""
    from swarph_cli.commands.onboard import run_onboard

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    token = tmp_path / "operator.token"
    token.write_text(KEY + "\n", encoding="utf-8")

    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "OK"
    _Table.status = 200
    _Table.raw = b"{}"
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc == 0, (rc, err.err, err.out)
        assert "swarph-me:" not in err.err
        state = tmp_path / "empty-object"
        rc = run_onboard([
            "alice", "--gateway", gateway, "--token-file", str(token),
            "--state-dir", str(state),
        ])
        err = capsys.readouterr()
        assert rc != 0
        assert _UNUSABLE in err.err
        assert "registered_unratified=true" not in err.out
        assert "ok (registered" not in err.out
        assert not (state / "alice").exists()
        assert "Traceback" not in err.err
    finally:
        server.shutdown()
        server.server_close()

    _Table.status = 201
    _Table.raw = json.dumps({
        "status": "registered",
        "registered_unratified": True,
        "token_status": "existing",
    }).encode()
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        state = tmp_path / "promised"
        rc = run_onboard([
            "alice", "--gateway", gateway, "--token-file", str(token),
            "--state-dir", str(state),
        ])
        err = capsys.readouterr()
        assert rc == 0, (rc, err.err)
        assert "registered" in err.out
        assert (state / "alice" / "inbox.log").is_file()
        assert "Traceback" not in err.err
    finally:
        server.shutdown()
        server.server_close()


_SHORT = ("0", "5", "t", "http", "the")


def _whole(err: str, origin: str, sentence: str) -> None:
    """The origin and our sentence stand whole on stderr."""
    assert f"{origin} {sentence}" in err, err
    assert "Traceback" not in err


def test_our_stderr_keeps_sentences_and_numbers(tmp_path, monkeypatch, capsys):
    """Nothing of ours on stderr is cleaned. Server words on stdout still are."""
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench
    from swarph_cli.http_redirect import PORT_SENTENCE
    from swarph_cli.operator.api import _Refusal, asked_clause, present

    sentences = (
        "the connection failed",
        "500",
        "404",
        "401 check the token and what this name may read",
        PORT_SENTENCE,
        "redirect to another origin refused, the request carries something of ours",
    )
    dirty_url = "http://127.0.0.1:9?v=0&a=5&b=t&c=http&d=the"
    for sentence in sentences:
        plain = asked_clause("http://127.0.0.1:9", sentence)
        dirty = asked_clause(dirty_url, sentence, *_SHORT)
        assert plain == dirty == f"http://127.0.0.1:9 {sentence}"
        refused = _Refusal(500, "", sentence)
        assert present(refused, "http://127.0.0.1:9") == present(
            refused, dirty_url, *_SHORT,
        ) == [("stderr", f"http://127.0.0.1:9 {sentence}")]

    wordy = _Refusal(404, "keep 0 5 t http the end", "404")
    shown = present(wordy, dirty_url, *_SHORT)
    assert ("stderr", "http://127.0.0.1:9 404") in shown
    stdout = [line for stream, line in shown if stream == "stdout"]
    assert stdout and "keep" in stdout[0] and "end" in stdout[0]
    assert "0" not in stdout[0] and "http" not in stdout[0]

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    queries = (
        "v=0", "v=4", "v=5", "raw=1", "x=:", "x=/", "x=127.0.0.1", "v=404",
    )
    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "nope"
    _Table.raw = b"{}"
    server = _serve(_Table)
    cache = tmp_path / "prices.json"
    monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(cache))
    try:
        port = server.server_address[1]
        origin = f"http://127.0.0.1:{port}"
        for status, sentence in (
            (404, "404"),
            (500, "500"),
            (401, "401 check the token and what this name may read"),
        ):
            _Table.status = status
            for query in queries:
                prices_mod._MAP = None
                prices_mod._reach_problem = None
                if cache.exists():
                    cache.unlink()
                monkeypatch.setenv(
                    "SWARPH_BENCH_PRICE_URL", f"{origin}/p.json?{query}",
                )
                rc = run_bench(["prices"])
                err = capsys.readouterr()
                assert rc != 0, (status, query, err.err)
                _whole(err.err, origin, sentence)
                assert "not a usable address" not in err.err
        # A user and a one-letter password never reach the server on this
        # interpreter: the host handed to the dialer still contains them.
        # The origin on stderr is still the host and the port, whole.
        for user_url, secret in (
            (f"http://u:1@{origin.split('://', 1)[1]}/p.json", "u:1@"),
            (f"http://u:t@{origin.split('://', 1)[1]}/p.json?v=0", "u:t@"),
        ):
            prices_mod._MAP = None
            prices_mod._reach_problem = None
            if cache.exists():
                cache.unlink()
            monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", user_url)
            rc = run_bench(["prices"])
            err = capsys.readouterr()
            assert rc != 0, err.err
            _whole(err.err, origin, "the connection failed")
            assert secret not in err.err and secret not in err.out
        _Table.status = 404
        _Table.raw = json.dumps({"detail": "keep 0 5 t http the end"}).encode()
        prices_mod._MAP = None
        prices_mod._reach_problem = None
        if cache.exists():
            cache.unlink()
        monkeypatch.setenv(
            "SWARPH_BENCH_PRICE_URL", f"{origin}/p.json?v=0&a=5&b=t&c=http&d=the",
        )
        rc = run_bench(["prices"])
        err = capsys.readouterr()
        assert rc != 0
        _whole(err.err, origin, "404")
        assert "keep" in err.out and "end" in err.out
        assert "0" not in err.out and "http" not in err.out
    finally:
        server.shutdown()
        server.server_close()

    closed = _closed_port()
    origin = closed
    for query in queries:
        prices_mod._MAP = None
        prices_mod._reach_problem = None
        if cache.exists():
            cache.unlink()
        monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", f"{closed}/p.json?{query}")
        rc = run_bench(["prices"])
        err = capsys.readouterr()
        assert rc != 0, (query, err.err)
        _whole(err.err, origin, "the connection failed")


class _Invented(Exception):
    pass


class _Step:
    """A response whose enter, read, or exit raises one invented exception."""

    def __init__(self, status: int, body: bytes, fail: str | None):
        self.status = status
        self.code = status
        self._body = body
        self._fail = fail

    def __enter__(self):
        if self._fail == "enter":
            raise _Invented(WORD)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fail == "exit":
            raise _Invented(WORD)
        return False

    def read(self):
        if self._fail == "read":
            raise _Invented(WORD)
        return self._body

    def close(self):
        return None


def test_a_deep_refusal_and_a_cleaner_exception_are_the_number(
    tmp_path, monkeypatch, capsys,
):
    """A refusal whose body or cleaner raises is the number. Ctrl-C still passes."""
    import urllib.request

    import swarph_cli.operator.api as api

    real_open = urllib.request.urlopen
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    calls = _count_calls(monkeypatch)
    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "missing"
    _Table.status = 404
    _Table.raw = (b"[" * 900) + b"0" + (b"]" * 900)
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        _run_surface(
            tmp_path, monkeypatch, capsys, gateway, "deep-list", calls,
            sentence="404", state=tmp_path / "deep-list",
        )
        from swarph_cli.bench import prices as prices_mod
        from swarph_cli.commands.bench import run_bench
        from swarph_cli.commands.onboard import run_onboard

        token = tmp_path / "operator.token"
        token.write_text(KEY + "\n", encoding="utf-8")
        cache = tmp_path / "deep-prices.json"
        monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(cache))
        for status in (401, 404, 409, 500):
            for kind, depth in (("list", 50), ("list", 900), ("object", 50), ("object", 900)):
                raw = (
                    (b"[" * depth) + b"0" + (b"]" * depth)
                    if kind == "list"
                    else (b'{"a":' * depth) + b"0" + (b"}" * depth)
                )
                _Table.status = status
                _Table.raw = raw
                label = f"{status}-{kind}-{depth}"
                calls["n"] = 0
                rc = _me(tmp_path, gateway, ["channels"])
                err = capsys.readouterr()
                _quiet(rc, err, WORD, label, calls)
                assert str(status) in err.err, (label, err.err, err.out)
                assert "Traceback" not in err.err + err.out
                state = tmp_path / label
                calls["n"] = 0
                rc = run_onboard([
                    "alice", "--gateway", gateway, "--token-file", str(token),
                    "--state-dir", str(state),
                ])
                err = capsys.readouterr()
                _quiet(rc, err, WORD, "onboard " + label, calls)
                assert str(status) in err.err, (label, err.err)
                assert "registered_unratified=true" not in err.out
                monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", gateway + "/p.json")
                for extra in ([], ["--refresh"]):
                    calls["n"] = 0
                    prices_mod._MAP = None
                    prices_mod._reach_problem = None
                    if cache.exists():
                        cache.unlink()
                    rc = run_bench(["prices", *extra])
                    err = capsys.readouterr()
                    _quiet(rc, err, WORD, "prices " + label, calls)
                    assert str(status) in err.err, (label, extra, err.err, err.out)
                    assert "not a usable address" not in err.err
    finally:
        server.shutdown()
        server.server_close()

    _Table.status = 404
    _Table.raw = b'{"detail":"hi"}'
    server = _serve(_Table)

    def _boom(*args, **kwargs):
        raise _Invented(WORD)

    monkeypatch.setattr(api, "_one_line", _boom)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        _run_surface(
            tmp_path, monkeypatch, capsys, gateway, "cleaner", calls,
            sentence="404", state=tmp_path / "cleaner",
        )
    finally:
        server.shutdown()
        server.server_close()

    def _install(fail, status, body):
        def _open(req, timeout=None):
            if fail == "open":
                raise _Invented(WORD)
            return _Step(status, body, fail)
        monkeypatch.setattr(api.urllib.request, "urlopen", _open)

    for fail in ("open", "enter", "read", "exit"):
        _install(fail, 200, b'{"channels": []}')
        rc = _me(tmp_path, "http://127.0.0.1:9", ["channels"])
        err = capsys.readouterr()
        assert rc != 0, fail
        assert WORD not in err.err + err.out
        assert "_Invented" not in err.err and "Traceback" not in err.err
        if fail == "open":
            assert "the connection failed" in err.err
        else:
            assert _UNUSABLE in err.err
        _install(fail, 404, b'{"detail":"hi"}')
        rc = _me(tmp_path, "http://127.0.0.1:9", ["channels"])
        err = capsys.readouterr()
        assert rc != 0, fail
        assert WORD not in err.err + err.out
        assert "Traceback" not in err.err
        if fail == "open":
            assert "the connection failed" in err.err
        else:
            assert "404" in err.err
            assert _UNUSABLE not in err.err

    _Table.mode = "short"
    _Table.status = 404
    _Table.raw = b'{"detail":"hi"}'
    server = _serve(_Table)
    try:
        gateway = f"http://127.0.0.1:{server.server_address[1]}"
        monkeypatch.setattr(api.urllib.request, "urlopen", real_open)
        rc = _me(tmp_path, gateway, ["channels"])
        err = capsys.readouterr()
        assert rc != 0
        assert "404" in err.err and "Traceback" not in err.err
    finally:
        server.shutdown()
        server.server_close()

    def _empty(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "missing", None, None)

    monkeypatch.setattr(api.urllib.request, "urlopen", _empty)
    rc = _me(tmp_path, "http://127.0.0.1:9", ["show", "1"])
    err = capsys.readouterr()
    assert rc != 0
    assert "404" in err.err and _UNUSABLE not in err.err
    assert "Traceback" not in err.err

    def _cut(req, timeout=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(api.urllib.request, "urlopen", _cut)
    with pytest.raises(KeyboardInterrupt):
        api.request_json("GET", "http://127.0.0.1:9/x", "")

    def _leave(req, timeout=None):
        raise SystemExit(3)

    monkeypatch.setattr(api.urllib.request, "urlopen", _leave)
    with pytest.raises(SystemExit):
        api.request_json("GET", "http://127.0.0.1:9/x", "")

    def _open_ok(req, timeout=None):
        return _Step(404, b'{"detail":"hi"}', None)

    monkeypatch.setattr(api.urllib.request, "urlopen", _open_ok)
    monkeypatch.setattr(api, "_one_line", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        api.request_json("GET", "http://127.0.0.1:9/x", "")
    monkeypatch.setattr(api, "_one_line", lambda *a, **k: (_ for _ in ()).throw(SystemExit(3)))
    with pytest.raises(SystemExit):
        api.request_json("GET", "http://127.0.0.1:9/x", "")


def test_standins_read_the_post_body_before_they_answer():
    """The first byte of an answer is written only after the POST body is read."""
    import io

    payload = b'{"content":"hello-2246"}'

    class _Headers:
        def get(self, key, default=None):
            if key == "Content-Length":
                return str(len(payload))
            return default

    def drive(cls, method):
        body = io.BytesIO(payload)
        seen = {}

        class _Out(io.BytesIO):
            def write(self, data):
                if "at" not in seen:
                    seen["at"] = body.tell()
                return super().write(data)

        handler = cls.__new__(cls)
        handler.headers = _Headers()
        handler.rfile = body
        handler.wfile = _Out()
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} /x HTTP/1.1"
        handler.command = method
        handler.path = "/x"
        handler.close_connection = True
        getattr(handler, "do_" + method)()
        assert seen.get("at") == len(payload), (cls.__name__, method, seen.get("at"))

    _Table.mode = "full"
    _Table.location = None
    _Table.reason = "OK"
    _Table.status = 200
    _Table.raw = b"{}"
    _JsonStatus.code = 200
    _JsonStatus.body = {"channels": []}
    for cls, method in (
        (_Redirect, "POST"),
        (_JsonStatus, "POST"),
        (_CardThenRefuse, "POST"),
        (_CardThenRefuse, "GET"),
        (_Table, "POST"),
    ):
        drive(cls, method)


def test_the_port_sentence_is_taken_by_name(tmp_path, monkeypatch, capsys):
    """The port sentence is the name from card #2256, not a second copy."""
    from pathlib import Path

    import swarph_cli.http_redirect as redirect
    import swarph_cli.operator.api as api

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    sentence = redirect.PORT_SENTENCE
    rc = _me(tmp_path, "http://127.0.0.1:99999", ["channels"])
    err = capsys.readouterr()
    assert rc != 0
    _assert_said(err.err, err.out, "http://127.0.0.1:99999", sentence)
    assert "the connection failed" not in err.err
    assert sentence not in Path(api.__file__).read_text(encoding="utf-8")


_GLUED = "Qk7glued"


def test_a_glued_key_is_not_part_of_the_place(tmp_path, monkeypatch, capsys):
    """A key glued with &, :, ; or onto the host is not a part of the place.

    The place is built from clean parts. It is not cleaned afterwards.
    99999, an IPv6 host and a name with an umlaut stay whole.
    """
    from swarph_cli.bench import prices as prices_mod
    from swarph_cli.commands.bench import run_bench
    from swarph_cli.commands.onboard import run_onboard
    from swarph_cli.operator import api

    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    spellings = (
        f"http://127.0.0.1:1&k={_GLUED}",
        f"http://127.0.0.1:{_GLUED}",
        f"http://127.0.0.1;{_GLUED}",
        f"http://host&k={_GLUED}",
    )
    for url in spellings:
        assert _GLUED not in api.asked_place(url)
        assert _GLUED not in api.asked_place(url, fallback="the price source")
    assert api.asked_place(f"http://host&k={_GLUED}") == "the gateway"
    assert api.asked_place(
        f"http://127.0.0.1;{_GLUED}", fallback="the price source",
    ) == "the price source"
    assert api.asked_place("http://127.0.0.1:99999") == "http://127.0.0.1:99999"
    assert api.asked_place("http://[::1]:9") == "http://[::1]:9"
    assert api.asked_place("http://bücher.example") == "http://bücher.example"
    assert api.asked_place("ftp://127.0.0.1/x") == "the gateway"
    assert api.asked_place(
        "ftp://127.0.0.1/x", fallback="the price source",
    ) == "the price source"

    token = tmp_path / "operator.token"
    token.write_text(KEY + "\n", encoding="utf-8")
    for url in spellings:
        rc = _me(tmp_path, url, ["channels"])
        err = capsys.readouterr()
        assert rc != 0
        assert _GLUED not in err.err + err.out
        assert "Traceback" not in err.err

        state = tmp_path / "glued-state"
        rc = run_onboard([
            "alice", "--gateway", url, "--token-file", str(token),
            "--state-dir", str(state),
        ])
        err = capsys.readouterr()
        assert rc != 0
        # The step line on stdout still prints the gateway as given (#2254).
        assert _GLUED not in err.err
        assert "registered" not in err.out

        monkeypatch.setattr(prices_mod, "_CACHE_PATH", str(tmp_path / "no-glued.json"))
        monkeypatch.setattr(prices_mod, "_MAP", None)
        monkeypatch.setenv("SWARPH_BENCH_PRICE_URL", url)
        prices_mod._reach_problem = None
        rc = run_bench(["prices"])
        err = capsys.readouterr()
        assert rc != 0
        assert _GLUED not in err.err + err.out
        assert "Traceback" not in err.err


def test_garbage_reads_the_post_body_before_it_answers():
    """The raw stand-in reads Content-Length before it writes."""
    import socket

    payload = b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n"
    sock, url = _garbage(payload)
    port = int(url.rsplit(":", 1)[1])
    try:
        client = socket.create_connection(("127.0.0.1", port), timeout=2)
        try:
            client.sendall(
                b"POST /peers/register HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 4\r\n"
                b"\r\n"
            )
            client.settimeout(0.4)
            try:
                early = client.recv(32)
            except (TimeoutError, socket.timeout):
                early = b""
            assert early == b""
            client.sendall(b"body")
            client.settimeout(2)
            late = b""
            while len(late) < 4:
                chunk = client.recv(64)
                if not chunk:
                    break
                late += chunk
            assert late.startswith(b"HTTP/")
        finally:
            client.close()
    finally:
        sock.close()
