"""Card #2209: regression tests for the six faults in `swarph join`.

Uses only a local loopback ThreadingHTTPServer; never touches a live gateway or network.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import queue
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

DEVICE = "D" * 43
TOKEN = "T" * 43
PEER = "new-peer"
WITNESS = "fixture-witness"


def _make_gateway(handler_override=None):
    calls = []
    responses = {}
    events = {}

    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b""
            body_in = json.loads(raw) if raw else None
            calls.append((self.command, self.path, body_in, self.headers.get("Authorization")))

            if handler_override is not None and handler_override(self, body_in, events, responses):
                return

            if self.path in events:
                ev = events[self.path]
                if "entered" in ev:
                    ev["entered"].set()
                if "wait" in ev:
                    ev["wait"].wait(timeout=5.0)

            reply = responses.get(self.path)
            if callable(reply):
                reply = reply(self, body_in)
            if reply == "close":
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            if reply is None:
                defaults = {
                    "/join/requests": (201, {
                        "request_id": "fixture-request",
                        "device_code": DEVICE,
                        "user_code": "ABCD-EFGH",
                        "expires_in": 900,
                        "interval": 5,
                    }),
                    "/join/token": (200, {
                        "name": PEER,
                        "peer_token": TOKEN,
                        "witness": WITNESS,
                        "registered_unratified": True,
                    }),
                    "/whoami": (200, {"peer": PEER}),
                    "/messages": (200, {"id": 1}),
                }
                status, payload_obj = defaults.get(self.path, (404, {"error": "unknown"}))
            elif isinstance(reply, tuple):
                status, payload_obj = reply
            else:
                status = 201 if self.path == "/join/requests" else 200
                payload_obj = reply

            payload = json.dumps(payload_obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except BrokenPipeError:
                pass

        do_GET = do_POST = _handle

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    return server, thread, url, calls, responses, events


@pytest.fixture
def gateway():
    server, thread, url, calls, responses, events = _make_gateway()
    try:
        yield url, calls, responses, events
    finally:
        for ev in events.values():
            if "wait" in ev:
                ev["wait"].set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("MESH_GATEWAY_URL", "MESH_GATEWAY_TOKEN", "SWARPH_SELF", "PYTHONUNBUFFERED")}
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    return env


def _spawn_join(home: Path, *args: str, **kwargs) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "swarph_cli.main", "join", *args],
        env=_env(home),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **kwargs,
    )


def _read_line_with_timeout(stream, timeout: float = 2.0) -> str | None:
    q: queue.Queue[str] = queue.Queue()

    def _reader():
        q.put(stream.readline())

    threading.Thread(target=_reader, daemon=True).start()
    try:
        return q.get(timeout=timeout)
    except queue.Empty:
        return None


def _run_join_cli(home: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "swarph_cli.main", "join", *args],
        env=_env(home),
        input="",
        text=True,
        capture_output=True,
        timeout=10,
    )


# ── Fault 1: Flush `Code: ...` on a pipe ────────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="POSIX pipe flushing test")
def test_fault1_code_line_flushed_immediately_on_pipe(tmp_path, gateway):
    url, calls, _, events = gateway
    entered = threading.Event()
    release = threading.Event()
    events["/join/token"] = {"entered": entered, "wait": release}

    proc = _spawn_join(tmp_path, url, "--name", PEER)
    try:
        assert entered.wait(timeout=3.0), "subprocess never reached /join/token"
        first = _read_line_with_timeout(proc.stdout, timeout=2.0)
        assert first is not None and "local loopback HTTP (this machine only)." in first, (
            f"expected flushed loopback transport line before /join/token released, got {first!r}"
        )
        line = _read_line_with_timeout(proc.stdout, timeout=2.0)
        assert line is not None and "Code: ABCD-EFGH" in line, (
            f"expected flushed 'Code: ABCD-EFGH' before /join/token released, got {line!r}"
        )
        release.set()
        rest_out, err = proc.communicate(timeout=5.0)
        assert proc.returncode == 0, err
        assert TOKEN not in first + line + rest_out + err
        assert DEVICE not in first + line + rest_out + err
    finally:
        release.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


# ── Fault 2: Closed stdin (`fd 0` closed) ───────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="POSIX closed fd 0 test")
def test_fault2_closed_stdin_fd0_exits_zero_and_saves_files(tmp_path, gateway):
    url, calls, _, _ = gateway
    result = subprocess.run(
        [sys.executable, "-m", "swarph_cli.main", "join", url, "--name", PEER, "--allow-unsafe-http"],
        env=_env(tmp_path),
        text=True,
        capture_output=True,
        timeout=10,
        preexec_fn=lambda: os.close(0),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
    config_path = tmp_path / ".config" / "swarph" / f"{PEER}.join.json"
    assert token_path.read_text().strip() == TOKEN
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert json.loads(config_path.read_text()) == {
        "name": PEER,
        "gateway": url,
        "token_file": str(token_path),
    }
    assert TOKEN not in result.stdout + result.stderr
    assert DEVICE not in result.stdout + result.stderr


def test_fault2_stdin_is_tty_handles_none_and_errors(monkeypatch):
    from swarph_cli.commands.join import _stdin_is_tty

    monkeypatch.setattr(sys, "stdin", None)
    assert _stdin_is_tty() is False

    for exc in (AttributeError("no isatty"), OSError("bad fd"), ValueError("closed")):
        class BadStdin:
            def isatty(self, _e=exc):
                raise _e

        monkeypatch.setattr(sys, "stdin", BadStdin())
        assert _stdin_is_tty() is False


# ── Fault 3: SIGTERM cleanup before save, never deleting saved token ────────

@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM test")
def test_fault3_sigterm_before_save_cleans_up_so_retry_succeeds(tmp_path, gateway):
    url, calls, _, events = gateway
    entered = threading.Event()
    release = threading.Event()
    events["/join/token"] = {"entered": entered, "wait": release}

    proc = _spawn_join(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    try:
        assert entered.wait(timeout=3.0), "subprocess never reached /join/token"
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=5.0)
        assert proc.returncode != 0
        token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
        config_path = tmp_path / ".config" / "swarph" / f"{PEER}.join.json"
        assert not token_path.exists(), "empty reservation token file leaked after SIGTERM"
        assert not config_path.exists(), "empty reservation config file leaked after SIGTERM"
        assert "credential kept" not in (out + err).lower()
        assert TOKEN not in out + err
        assert DEVICE not in out + err
    finally:
        release.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)

    # Immediate retry with the same peer name must succeed cleanly.
    events.pop("/join/token", None)
    retry = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    assert retry.returncode == 0, retry.stdout + retry.stderr
    token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
    assert token_path.read_text().strip() == TOKEN
    assert token_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM test")
def test_fault3_sigterm_after_save_preserves_token_and_reports_kept(tmp_path, gateway):
    url, calls, _, events = gateway
    entered = threading.Event()
    release = threading.Event()
    events["/whoami"] = {"entered": entered, "wait": release}

    proc = _spawn_join(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    try:
        assert entered.wait(timeout=3.0), "subprocess never reached /whoami"
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=5.0)
        token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
        config_path = tmp_path / ".config" / "swarph" / f"{PEER}.join.json"
        assert proc.returncode == 1
        assert token_path.exists(), "saved token file must never be deleted on SIGTERM"
        assert token_path.read_text().strip() == TOKEN
        assert token_path.stat().st_mode & 0o777 == 0o600
        assert not config_path.exists(), "unsaved join.json reservation must be removed"
        assert "credential kept" in err
        assert str(token_path) in err
        assert TOKEN not in out + err
        assert DEVICE not in out + err
    finally:
        release.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal handler test")
def test_fault3_sigterm_handler_restored_after_run_join(tmp_path, gateway, monkeypatch):
    from swarph_cli.commands.join import run_join

    url, _, _, _ = gateway
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO())

    def sentinel(*_a):
        return None

    old = signal.signal(signal.SIGTERM, sentinel)
    try:
        assert run_join([url, "--name", PEER, "--allow-unsafe-http"]) == 0
        assert signal.getsignal(signal.SIGTERM) is sentinel
    finally:
        signal.signal(signal.SIGTERM, old)


@pytest.mark.skipif(os.name == "nt", reason="POSIX reservation test")
def test_fault3_exclusive_cleans_up_on_base_exception(tmp_path, monkeypatch):
    from swarph_cli.commands.join import _Terminated, _exclusive

    target = tmp_path / "reserved.peer_token"

    def boom(*_):
        raise _Terminated()

    monkeypatch.setattr(os, "fchmod", boom)
    with pytest.raises(_Terminated):
        _exclusive(target)
    assert not target.exists()


# ── Fault 4: `409 name_unavailable` text ────────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@pytest.mark.parametrize("body", [
    {"error": "name_unavailable"},
    {"detail": "name_unavailable"},
])
def test_fault4_409_name_unavailable_reports_clear_message(tmp_path, gateway, body):
    url, calls, responses, _ = gateway
    responses["/join/requests"] = (409, body)
    result = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    assert result.returncode == 1
    assert "name_unavailable" in result.stderr
    assert "already taken" in result.stderr
    assert PEER in result.stderr
    assert not (tmp_path / ".config" / "swarph" / f"{PEER}.peer_token").exists()
    assert not (tmp_path / ".config" / "swarph" / f"{PEER}.join.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@pytest.mark.parametrize("status, body", [
    (409, {"error": "other_conflict"}),
    (500, {"error": "name_unavailable"}),
])
def test_fault4_other_refused_statuses_keep_request_refused_text(tmp_path, gateway, status, body):
    url, _, responses, _ = gateway
    responses["/join/requests"] = (status, body)
    result = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    assert result.returncode == 1
    assert f"join request refused (HTTP {status})" in result.stderr


# ── Fault 5: `'credential kept'` on every post-save exit ────────────────────

def _assert_token_kept(home: Path, out: str, err: str):
    token_path = home / ".config" / "swarph" / f"{PEER}.peer_token"
    assert token_path.exists()
    assert token_path.read_text().strip() == TOKEN
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert "credential kept" in err
    assert str(token_path) in err
    assert TOKEN not in out + err
    assert DEVICE not in out + err


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault5_whoami_transport_drop_reports_credential_kept(tmp_path, gateway):
    url, _, responses, _ = gateway
    responses["/whoami"] = "close"
    result = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    assert result.returncode == 1
    _assert_token_kept(tmp_path, result.stdout, result.stderr)
    assert not (tmp_path / ".config" / "swarph" / f"{PEER}.join.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault5_whoami_identity_mismatch_reports_credential_kept(tmp_path, gateway):
    url, _, responses, _ = gateway
    responses["/whoami"] = (200, {"peer": "other-peer"})
    result = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    assert result.returncode == 1
    assert "identity check failed" in result.stderr
    _assert_token_kept(tmp_path, result.stdout, result.stderr)
    assert not (tmp_path / ".config" / "swarph" / f"{PEER}.join.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault5_join_json_write_oserror_reports_credential_kept(tmp_path, gateway, monkeypatch, capsys):
    from swarph_cli.commands import join as join_mod

    url, _, _, _ = gateway
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    real_write = join_mod._write
    call_count = {"n": 0}

    def fail_second_write(fd, value):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise OSError("disk full")
        return real_write(fd, value)

    monkeypatch.setattr(join_mod, "_write", fail_second_write)
    rc = join_mod.run_join([url, "--name", PEER, "--allow-unsafe-http"])
    captured = capsys.readouterr()
    assert rc == 1
    _assert_token_kept(tmp_path, captured.out, captured.err)
    assert not (tmp_path / ".config" / "swarph" / f"{PEER}.join.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGINT test")
def test_fault5_sigint_during_whoami_reports_credential_kept(tmp_path, gateway):
    url, _, _, events = gateway
    entered = threading.Event()
    release = threading.Event()
    events["/whoami"] = {"entered": entered, "wait": release}

    proc = _spawn_join(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    try:
        assert entered.wait(timeout=3.0), "subprocess never reached /whoami"
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=5.0)
        assert proc.returncode == 1
        _assert_token_kept(tmp_path, out, err)
        assert not (tmp_path / ".config" / "swarph" / f"{PEER}.join.json").exists()
    finally:
        release.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault5_interactive_eoferror_reports_credential_kept(tmp_path, gateway, monkeypatch, capsys):
    from swarph_cli.commands.join import run_join

    url, _, _, _ = gateway
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def raise_eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", raise_eof)
    rc = run_join([url, "--name", PEER, "--allow-unsafe-http"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "handshake incomplete" in captured.err
    _assert_token_kept(tmp_path, captured.out, captured.err)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault5_blank_interactive_answer_reports_credential_kept(tmp_path, gateway, monkeypatch, capsys):
    from swarph_cli.commands.join import run_join

    url, _, _, _ = gateway
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    answers = iter(["one", "  ", "three", "four"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    rc = run_join([url, "--name", PEER, "--allow-unsafe-http"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "handshake incomplete" in captured.err
    _assert_token_kept(tmp_path, captured.out, captured.err)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault5_messages_500_reports_credential_kept_and_onboard_next(tmp_path, gateway, monkeypatch, capsys):
    from swarph_cli.commands.join import run_join

    url, _, responses, _ = gateway
    responses["/messages"] = (500, {"error": "boom"})
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    answers = iter(["a", "b", "c", "d"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    rc = run_join([url, "--name", PEER, "--allow-unsafe-http"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "handshake send failed" in captured.err
    assert "Next, on this machine:" in captured.out
    assert f"swarph onboard {PEER}" in captured.out
    _assert_token_kept(tmp_path, captured.out, captured.err)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault5_secret_values_scrubbed_from_error_message(tmp_path, gateway, monkeypatch, capsys):
    from swarph_cli.commands import join as join_mod

    url, _, _, _ = gateway
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    real_request = join_mod._request

    def leaky_request(u, method, path, body=None, token=None, timeout=15, *, transport=None):
        if path == "/whoami":
            raise join_mod.JoinError(f"bad token={TOKEN} device={DEVICE}", code="gateway_error")
        return real_request(u, method, path, body=body, token=token, timeout=timeout, transport=transport)

    monkeypatch.setattr(join_mod, "_request", leaky_request)
    rc = join_mod.run_join([url, "--name", PEER, "--allow-unsafe-http"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "<REDACTED>" in captured.err
    _assert_token_kept(tmp_path, captured.out, captured.err)


# ── Fault 6: `--json` NDJSON event stream ───────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="POSIX pipe flushing test")
def test_fault6_json_success_stream_flushes_code_then_approved(tmp_path, gateway):
    url, calls, _, events = gateway
    entered = threading.Event()
    release = threading.Event()
    events["/join/token"] = {"entered": entered, "wait": release}

    proc = _spawn_join(tmp_path, url + "/", "--name", PEER, "--json")
    try:
        assert entered.wait(timeout=3.0), "subprocess never reached /join/token"
        first_line = _read_line_with_timeout(proc.stdout, timeout=2.0)
        assert first_line is not None and first_line.strip(), "expected flushed code JSON event"
        code_ev = json.loads(first_line)
        assert code_ev == {
            "event": "code",
            "name": PEER,
            "gateway": url,
            "user_code": "ABCD-EFGH",
            "expires_in": 900,
            "interval": 5,
            "transport": "loopback_http",
            "approve_command": f"swarph mesh approve ABCD-EFGH --gateway {shlex.quote(url + '/')} --witness <peer>",
        }
        release.set()
        rest_out, err = proc.communicate(timeout=5.0)
        assert proc.returncode == 0, err
        assert err == "", f"expected zero stderr in --json mode, got {err!r}"
        lines = [ln for ln in rest_out.splitlines() if ln.strip()]
        assert len(lines) == 1, f"expected exactly one trailing JSON line, got {lines!r}"
        approved_ev = json.loads(lines[0])
        token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
        config_path = tmp_path / ".config" / "swarph" / f"{PEER}.join.json"
        assert approved_ev["event"] == "approved"
        assert approved_ev["name"] == PEER
        assert approved_ev["gateway"] == url
        assert approved_ev["witness"] == WITNESS
        assert approved_ev["registered_unratified"] is True
        assert approved_ev["credential_kept"] is True
        assert approved_ev["token_file"] == str(token_path)
        assert approved_ev["config_file"] == str(config_path)
        assert approved_ev["handshake_sent"] is False
        assert isinstance(approved_ev["questions"], list) and len(approved_ev["questions"]) == 4
        assert approved_ev["next_command"] == (
            f"swarph onboard {shlex.quote(PEER)} --gateway {shlex.quote(url)} --token-file {shlex.quote(str(token_path))}"
        )
        all_output = first_line + rest_out + err
        assert TOKEN not in all_output
        assert DEVICE not in all_output
        assert not any(c[1] == "/messages" for c in calls)
    finally:
        release.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault6_json_name_unavailable_failure_stream(tmp_path, gateway):
    url, _, responses, _ = gateway
    responses["/join/requests"] = (409, {"error": "name_unavailable"})
    result = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http", "--json")
    assert result.returncode == 1
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    ev = json.loads(lines[0])
    assert ev["event"] == "failed"
    assert ev["name"] == PEER
    assert ev["gateway"] == url
    assert ev["error"] == "name_unavailable"
    assert "already taken" in ev["message"]
    assert ev["credential_kept"] is False
    assert ev["token_file"] is None
    assert ev["config_file"] is None
    assert TOKEN not in result.stdout
    assert DEVICE not in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@pytest.mark.parametrize("mode,expected_error", [
    ("mismatch", "identity_check_failed"),
    ("close", "gateway_error"),
])
def test_fault6_json_post_save_failure_stream(tmp_path, gateway, mode, expected_error):
    url, _, responses, _ = gateway
    responses["/whoami"] = (200, {"peer": "wrong"}) if mode == "mismatch" else "close"
    result = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http", "--json")
    assert result.returncode == 1
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    code_ev = json.loads(lines[0])
    fail_ev = json.loads(lines[1])
    token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
    assert code_ev["event"] == "code"
    assert fail_ev["event"] == "failed"
    assert fail_ev["error"] == expected_error
    assert fail_ev["credential_kept"] is True
    assert fail_ev["token_file"] == str(token_path)
    assert fail_ev["config_file"] is None
    assert "credential kept" in fail_ev["message"]
    assert str(token_path) in fail_ev["message"]
    assert token_path.exists() and token_path.stat().st_mode & 0o777 == 0o600
    assert TOKEN not in result.stdout
    assert DEVICE not in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_fault6_json_never_prompts_even_when_stdin_is_tty(tmp_path, gateway, monkeypatch, capsys):
    from swarph_cli.commands.join import run_join

    url, calls, _, _ = gateway
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def fail_input(_prompt=""):
        raise AssertionError("input() must never be called with --json")

    monkeypatch.setattr("builtins.input", fail_input)
    rc = run_join([url, "--name", PEER, "--allow-unsafe-http", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert [e["event"] for e in events] == ["code", "approved"]
    assert events[1]["handshake_sent"] is False
    assert not any(c[1] == "/messages" for c in calls)


# ── Help & README checks ────────────────────────────────────────────────────

def test_join_help_and_oo_document_new_behavior(tmp_path):
    for flags in ([], ["-OO"]):
        result = subprocess.run(
            [sys.executable, *flags, "-m", "swarph_cli.main", "join", "--help"],
            env=_env(tmp_path),
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        normalized = " ".join(result.stdout.split())
        assert "On a new machine, run swarph join first, then swarph onboard." in normalized
        assert "--json" in normalized
        assert "0600" in normalized
        assert "name_unavailable" in normalized
        assert "credential kept" in normalized


def test_readme_documents_swarph_join_before_onboard():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "swarph join" in readme.split("### `swarph guide`", 1)[0]
    join_idx = readme.index("### `swarph join`")
    onboard_idx = readme.index("### `swarph onboard` + `swarph ratify`")
    assert join_idx < onboard_idx
    section = readme[join_idx:onboard_idx]
    for term in ("--json", "`code`", "`approved`", "`failed`", "name_unavailable", "credential kept", "0600"):
        assert term in section, f"missing {term!r} in README swarph join section"


# ── Round 2 (#10658): Recovery `swarph onboard` command on post-save & retry ──

def _expected_onboard_cmd(name: str, gateway_url: str, token_path: Path) -> str:
    return (
        f"swarph onboard {shlex.quote(name)}"
        f" --gateway {shlex.quote(gateway_url.rstrip('/'))}"
        f" --token-file {shlex.quote(str(token_path))}"
    )


def _extract_onboard_line(text: str) -> str:
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() == "Next, on this machine:" and idx + 1 < len(lines):
            return lines[idx + 1]
    raise AssertionError(f"missing 'Next, on this machine:' block in output:\n{text}")


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage / SIGTERM")
@pytest.mark.parametrize("failure_mode", ["whoami_500", "whoami_mismatch", "whoami_close", "sigterm"])
@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_r2_post_save_failures_emit_onboard_command_text_and_json(
    tmp_path, gateway, failure_mode, json_mode
):
    url, _, responses, events = gateway
    args = [url, "--name", PEER, "--allow-unsafe-http"] + (["--json"] if json_mode else [])
    token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
    config_path = tmp_path / ".config" / "swarph" / f"{PEER}.join.json"
    expected_cmd = _expected_onboard_cmd(PEER, url, token_path)

    if failure_mode == "whoami_500":
        responses["/whoami"] = (500, {"error": "server_boom"})
    elif failure_mode == "whoami_mismatch":
        responses["/whoami"] = (200, {"peer": "other-peer"})
    elif failure_mode == "whoami_close":
        responses["/whoami"] = "close"

    if failure_mode == "sigterm":
        entered = threading.Event()
        release = threading.Event()
        events["/whoami"] = {"entered": entered, "wait": release}
        proc = _spawn_join(tmp_path, *args)
        try:
            assert entered.wait(timeout=3.0), "subprocess never reached /whoami"
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=5.0)
            returncode = proc.returncode
        finally:
            release.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)
    else:
        res = _run_join_cli(tmp_path, *args)
        returncode, stdout, stderr = res.returncode, res.stdout, res.stderr

    assert returncode == 1
    assert token_path.exists()
    assert token_path.read_text().strip() == TOKEN
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert not config_path.exists()
    assert TOKEN not in stdout + stderr
    assert DEVICE not in stdout + stderr

    if json_mode:
        assert stderr == ""
        lines = [ln for ln in stdout.splitlines() if ln.strip()]
        assert len(lines) == 2
        assert json.loads(lines[0])["event"] == "code"
        ev = json.loads(lines[1])
        assert ev["event"] == "failed"
        assert ev["credential_kept"] is True
        assert ev["token_file"] == str(token_path)
        assert ev["config_file"] is None
        assert ev["next_command"] == expected_cmd
        assert "credential kept" in ev["message"]
        assert str(token_path) in ev["message"]
    else:
        assert "swarph onboard" not in stdout
        assert "credential kept" in stderr
        assert str(token_path) in stderr
        assert _extract_onboard_line(stderr) == expected_cmd


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_r2_existing_peer_token_reports_path_and_onboard_command(tmp_path, gateway, json_mode):
    url, calls, responses, _ = gateway
    token_path = tmp_path / ".config" / "swarph" / f"{PEER}.peer_token"
    expected_cmd = _expected_onboard_cmd(PEER, url, token_path)

    # First run fails at /whoami 500, leaving <name>.peer_token saved with mode 0600.
    responses["/whoami"] = (500, {"error": "server_boom"})
    first = _run_join_cli(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    assert first.returncode == 1
    assert token_path.exists()
    assert token_path.read_text().strip() == TOKEN
    assert token_path.stat().st_mode & 0o777 == 0o600
    calls.clear()

    # Second run sees existing regular credential file without touching the gateway.
    args = [url, "--name", PEER, "--allow-unsafe-http"] + (["--json"] if json_mode else [])
    second = _run_join_cli(tmp_path, *args)
    assert second.returncode == 1
    assert calls == []
    assert token_path.read_text().strip() == TOKEN
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert TOKEN not in second.stdout + second.stderr
    assert DEVICE not in second.stdout + second.stderr
    assert "local storage failure" not in (second.stdout + second.stderr).lower()

    if json_mode:
        assert second.stderr == ""
        lines = [ln for ln in second.stdout.splitlines() if ln.strip()]
        assert len(lines) == 1
        ev = json.loads(lines[0])
        assert ev["event"] == "failed"
        assert ev["error"] == "credential_exists"
        assert ev["credential_kept"] is True
        assert ev["token_file"] == str(token_path)
        assert ev["config_file"] is None
        assert ev["next_command"] == expected_cmd
        assert str(token_path) in ev["message"]
        assert "local storage failure" not in ev["message"].lower()
    else:
        assert "swarph onboard" not in second.stdout
        assert str(token_path) in second.stderr
        assert _extract_onboard_line(second.stderr) == expected_cmd


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_r2_existing_peer_token_symlink_refused_without_onboard_command(tmp_path, gateway, json_mode):
    url, calls, _, _ = gateway
    folder = tmp_path / ".config" / "swarph"
    folder.mkdir(parents=True, mode=0o700)
    target = tmp_path / "real-secret.txt"
    target.write_text(TOKEN + "\n", encoding="utf-8")
    token_path = folder / f"{PEER}.peer_token"
    token_path.symlink_to(target)

    args = [url, "--name", PEER, "--allow-unsafe-http"] + (["--json"] if json_mode else [])
    res = _run_join_cli(tmp_path, *args)
    assert res.returncode == 1
    assert calls == []
    assert TOKEN not in res.stdout + res.stderr
    assert DEVICE not in res.stdout + res.stderr

    if json_mode:
        assert res.stderr == ""
        ev = json.loads(res.stdout.splitlines()[0])
        assert ev["event"] == "failed"
        assert ev["error"] == "storage_error"
        assert ev["credential_kept"] is False
        assert ev["token_file"] is None
        assert ev["next_command"] is None
        assert "symlink" in ev["message"].lower()
    else:
        assert "symlink" in res.stderr.lower()
        assert "swarph onboard" not in res.stdout + res.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_r2_control_chars_in_home_refused(tmp_path, gateway, monkeypatch, capsys):
    from swarph_cli.commands.join import run_join

    url, calls, _, _ = gateway
    bad_home = str(tmp_path / "bad\nhome")
    monkeypatch.setenv("HOME", bad_home)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    rc = run_join([url, "--name", PEER, "--allow-unsafe-http", "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert calls == []
    ev = json.loads(captured.out.splitlines()[0])
    assert ev["error"] == "storage_error"
    assert "invalid credential storage path" in ev["message"]
    assert ev["credential_kept"] is False
    assert ev["next_command"] is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell / credential storage")
def test_r2_printed_command_executes_against_standin_gateway_with_spaces_and_quotes(tmp_path, gateway):
    url, calls, responses, _ = gateway
    repo_root = Path(__file__).resolve().parents[1]
    spaced_home = tmp_path / "home with spaces and 'quotes' $(echo INJECTED; touch PWNED)"
    spaced_home.mkdir()
    token_path = spaced_home / ".config" / "swarph" / f"{PEER}.peer_token"

    import site

    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    shim = shim_dir / "swarph"
    # Keep user site-packages (where swarph_mesh/swarph_shared may live) reachable
    # while HOME is redirected to spaced_home.
    python_paths = [str(repo_root / "src")]
    user_site = site.getusersitepackages()
    if user_site and os.path.isdir(user_site):
        python_paths.append(user_site)
    shim_pythonpath = os.pathsep.join(python_paths)
    shim.write_text(
        "#!/bin/sh\n"
        f"PYTHONPATH={shlex.quote(shim_pythonpath)} "
        f"exec {shlex.quote(sys.executable)} -m swarph_cli.main \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    responses["/whoami"] = (500, {"error": "server_boom"})
    responses[f"/peers/{PEER}"] = (404, {"error": "not_found"})
    responses["/peers"] = (200, {"peers": [{"name": WITNESS, "ratified": True}]})
    responses["/peers/register"] = (200, {"registered_unratified": True, "token_status": "existing"})

    # Case A: join fails at /whoami 500 -> extract printed onboard command from stderr.
    fail_text = _run_join_cli(spaced_home, url, "--name", PEER, "--allow-unsafe-http")
    assert fail_text.returncode == 1
    assert "swarph onboard" not in fail_text.stdout
    cmd_a = _extract_onboard_line(fail_text.stderr)
    assert cmd_a == _expected_onboard_cmd(PEER, url, token_path)
    assert TOKEN not in fail_text.stdout + fail_text.stderr
    assert DEVICE not in fail_text.stdout + fail_text.stderr

    # Case B: second join hits existing token -> extract next_command from --json failed event.
    fail_json = _run_join_cli(spaced_home, url, "--name", PEER, "--allow-unsafe-http", "--json")
    assert fail_json.returncode == 1
    assert fail_json.stderr == ""
    ev = json.loads(fail_json.stdout.splitlines()[0])
    assert ev["error"] == "credential_exists"
    cmd_b = ev["next_command"]
    assert cmd_b == _expected_onboard_cmd(PEER, url, token_path)
    assert TOKEN not in fail_json.stdout
    assert DEVICE not in fail_json.stdout

    clean_env = {
        "PATH": f"{shim_dir}:/usr/bin:/bin",
        "HOME": str(spaced_home),
        "USERPROFILE": str(spaced_home),
        "TMPDIR": str(tmp_path),
    }

    for label, cmd in (("stderr-after-500", cmd_a), ("json-after-exists", cmd_b)):
        calls.clear()
        run = subprocess.run(
            ["/bin/sh", "-c", cmd],
            env=clean_env,
            cwd=tmp_path,
            text=True,
            capture_output=True,
            timeout=20,
        )
        assert run.returncode == 0, f"{label} failed:\n{run.stdout}\n{run.stderr}"
        assert not (tmp_path / "PWNED").exists(), f"{label} executed shell substitution!"
        assert "INJECTED" not in (run.stdout + run.stderr).replace(str(spaced_home), "")
        assert TOKEN not in run.stdout + run.stderr
        assert DEVICE not in run.stdout + run.stderr
        registers = [c for c in calls if c[:2] == ("POST", "/peers/register")]
        assert len(registers) == 1, f"{label} expected 1 register call, got {calls!r}"
        assert registers[0][2]["name"] == PEER
        assert registers[0][3] == f"Bearer {TOKEN}"


# ── Card #2209 / Obligation #10749: 404 against bundled `swarph gateway serve` ─

def _free_loopback_port() -> int:
    for _ in range(20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port != 8788:
            return port
    raise RuntimeError("could not allocate a non-8788 loopback port")


# A server from before card #2227: the same program without the join routes and /whoami.
_OLDER_SERVER = (
    "from swarph_cli.gateway import device_join\n"
    "device_join.install = lambda *args, **kwargs: None\n"
    "import runpy\n"
    "runpy.run_module('swarph_cli', run_name='__main__', alter_sys=True)\n"
)
older_server = pytest.mark.parametrize(
    "package_gateway_serve", [["-c", _OLDER_SERVER]], indirect=True, ids=["older"]
)


@pytest.fixture
def package_gateway_serve(tmp_path, request):
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    import http.client
    import site

    repo_root = Path(__file__).resolve().parents[1]
    port = _free_loopback_port()
    db_path = tmp_path / "gateway.db"
    op_token = "O" * 43
    op_token_file = tmp_path / "operator.token"
    op_token_file.write_text(op_token + "\n", encoding="utf-8")
    op_token_file.chmod(0o600)

    py_paths = [str(repo_root / "src")]
    if os.environ.get("PYTHONPATH"):
        py_paths.append(os.environ["PYTHONPATH"])
    user_site = site.getusersitepackages()
    if user_site and os.path.isdir(user_site):
        py_paths.append(user_site)

    env = _env(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)

    proc = subprocess.Popen(
        [
            sys.executable,
            *getattr(request, "param", ["-m", "swarph_cli"]),
            "gateway",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(db_path),
            "--token",
            op_token,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                raise RuntimeError(f"gateway serve exited early ({proc.returncode}):\n{out}\n{err}")
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
                conn.request("GET", "/health")
                resp = conn.getresponse()
                resp.read()
                conn.close()
                if resp.status == 200:
                    ready = True
                    break
            except OSError:
                time.sleep(0.05)
        if not ready:
            proc.terminate()
            out, err = proc.communicate(timeout=3)
            raise RuntimeError(f"gateway serve never returned 200 on /health:\n{out}\n{err}")
        yield f"http://127.0.0.1:{port}", op_token_file, env
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)


def _run_cli_with_home(home: Path, base_env: dict[str, str], *args: str, input_text: str = "") -> subprocess.CompletedProcess:
    env = dict(base_env)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    return subprocess.run(
        [sys.executable, "-m", "swarph_cli", *args],
        env=env,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=20,
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@older_server
def test_join_404_text_against_package_gateway_serve(tmp_path, package_gateway_serve):
    url, _op_file, base_env = package_gateway_serve
    carol_home = tmp_path / "carol_home"
    carol_home.mkdir()

    res = _run_cli_with_home(
        carol_home, base_env, "join", url, "--name", "carol"
    )
    assert res.returncode == 1
    assert "does not support device join" in res.stderr
    assert "HTTP 404 on /join/requests" in res.stderr
    assert "swarph onboard" in res.stderr
    assert "~/.config/swarph/carol.peer_token" in res.stderr
    assert "mode 600" in res.stderr
    assert [p for p in carol_home.rglob("*") if p.is_file()] == []
    assert not (carol_home / ".config" / "swarph" / "carol.peer_token").exists()
    assert not (carol_home / ".config" / "swarph" / "carol.join.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@older_server
def test_join_404_json_against_package_gateway_serve(tmp_path, package_gateway_serve):
    url, _op_file, base_env = package_gateway_serve
    carol_home = tmp_path / "carol_home"
    carol_home.mkdir()

    res = _run_cli_with_home(
        carol_home, base_env, "join", url, "--name", "carol", "--json"
    )
    assert res.returncode == 1
    assert res.stderr == ""
    lines = res.stdout.splitlines()
    assert len(lines) == 1
    ev = json.loads(lines[0])
    assert ev["event"] == "failed"
    assert ev["error"] == "join_unsupported"
    assert ev["credential_kept"] is False
    assert ev["token_file"] is None
    assert ev["config_file"] is None
    assert "onboard" in ev["message"]
    assert ".peer_token" in ev["message"]
    assert "600" in ev["message"]
    assert [p for p in carol_home.rglob("*") if p.is_file()] == []
    assert not (carol_home / ".config" / "swarph" / "carol.peer_token").exists()
    assert not (carol_home / ".config" / "swarph" / "carol.join.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@older_server
def test_preexisting_empty_config_dir_preserved_after_404_without_credentials(tmp_path, package_gateway_serve):
    url, op_file, base_env = package_gateway_serve
    carol_home = tmp_path / "carol_home"
    config_dir = carol_home / ".config" / "swarph"
    config_dir.mkdir(parents=True, mode=0o700)
    config_dir.chmod(0o700)

    res_text = _run_cli_with_home(
        carol_home, base_env, "join", url, "--name", "carol"
    )
    assert res_text.returncode == 1
    assert "HTTP 404 on /join/requests" in res_text.stderr

    res_json = _run_cli_with_home(
        carol_home, base_env, "join", url, "--name", "carol", "--json"
    )
    assert res_json.returncode == 1
    assert json.loads(res_json.stdout.splitlines()[0])["error"] == "join_unsupported"

    res_approve = _run_cli_with_home(
        carol_home,
        base_env,
        "mesh",
        "approve",
        "ABCD-EFGH",
        "--gateway",
        url,
        "--token-file",
        str(op_file),
        "--witness",
        "alice",
    )
    assert res_approve.returncode == 1
    assert "has no device join" in res_approve.stderr

    assert config_dir.is_dir()
    assert config_dir.stat().st_mode & 0o777 == 0o700
    assert [p for p in config_dir.rglob("*") if p.is_file()] == []
    assert [p for p in carol_home.rglob("*") if p.is_file()] == []


@older_server
def test_mesh_approve_404_against_package_gateway_serve(tmp_path, package_gateway_serve):
    url, op_file, base_env = package_gateway_serve
    op_home = tmp_path / "op_home"
    op_home.mkdir()

    res = _run_cli_with_home(
        op_home,
        base_env,
        "mesh",
        "approve",
        "ABCD-EFGH",
        "--gateway",
        url,
        "--token-file",
        str(op_file),
        "--witness",
        "alice",
    )
    assert res.returncode == 1
    assert "has no device join" in res.stderr
    assert "404" in res.stderr
    assert "refused or no longer pending" not in res.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_404_distinguished_from_refusal_and_request_not_found(tmp_path, monkeypatch, capsys):
    import argparse
    from swarph_cli.commands import join as join_mod

    # (a) approve_join with 404 {"error": "request_not_found"} keeps existing refusal
    server_a, thread_a, url_a, _, responses_a, _ = _make_gateway()
    try:
        responses_a["/join/requests/preview"] = (404, {"error": "request_not_found"})
        op_file = tmp_path / "op.token"
        op_file.write_text("O" * 43 + "\n", encoding="utf-8")
        op_file.chmod(0o600)
        args = argparse.Namespace(
            code="ABCD-EFGH",
            witness="alice",
            gateway=url_a,
            token_file=str(op_file),
            allow_unsafe_http=False,
            refuse=False,
        )
        assert join_mod.approve_join(args) == 1
        cap = capsys.readouterr()
        assert "refused or request is no longer pending" in cap.err
        assert "has no device join" not in cap.err

        # (b) run_join with 403 {"error": "browser_join_not_allowed"} keeps code="request_refused"
        home_b = tmp_path / "home_b"
        home_b.mkdir()
        responses_a["/join/requests"] = (403, {"error": "browser_join_not_allowed"})
        monkeypatch.setenv("HOME", str(home_b))
        monkeypatch.setattr(sys, "stdin", io.StringIO())
        assert join_mod.run_join([url_a, "--name", PEER, "--json"]) == 1
        cap = capsys.readouterr()
        assert cap.err == ""
        ev_b = json.loads(cap.out.splitlines()[0])
        assert ev_b["event"] == "failed"
        assert ev_b["error"] == "request_refused"
        assert ev_b["error"] != "join_unsupported"
        assert [p for p in home_b.rglob("*") if p.is_file()] == []
    finally:
        server_a.shutdown()
        server_a.server_close()
        thread_a.join(timeout=2)

    # (c) run_join with plain-text 404 emits code="join_unsupported" and saves no credential
    class PlainText404Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            body = b"Not Found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server_c = ThreadingHTTPServer(("127.0.0.1", 0), PlainText404Handler)
    thread_c = threading.Thread(target=server_c.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread_c.start()
    try:
        url_c = f"http://127.0.0.1:{server_c.server_port}"
        home_c = tmp_path / "home_c"
        home_c.mkdir()
        monkeypatch.setenv("HOME", str(home_c))
        monkeypatch.setattr(sys, "stdin", io.StringIO())
        assert join_mod.run_join([url_c, "--name", PEER, "--json"]) == 1
        cap = capsys.readouterr()
        assert cap.err == ""
        ev_c = json.loads(cap.out.splitlines()[0])
        assert ev_c["event"] == "failed"
        assert ev_c["error"] == "join_unsupported"
        assert [p for p in home_c.rglob("*") if p.is_file()] == []
    finally:
        server_c.shutdown()
        server_c.server_close()
        thread_c.join(timeout=2)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_readme_gateway_serve_handoff_against_package_server(tmp_path, package_gateway_serve):
    import re
    import shutil

    url, op_file, base_env = package_gateway_serve
    op_home = tmp_path / "op_home"
    new_home = tmp_path / "new_home"
    op_home.mkdir()
    new_home.mkdir()

    # Step 2 (Operator): onboard alice and bob in op_home.
    res_alice = _run_cli_with_home(
        op_home, base_env, "onboard", "alice", "--gateway", url, "--token-file", str(op_file)
    )
    assert res_alice.returncode == 0, res_alice.stdout + res_alice.stderr

    res_bob = _run_cli_with_home(
        op_home, base_env, "onboard", "bob", "--gateway", url, "--token-file", str(op_file)
    )
    assert res_bob.returncode == 0, res_bob.stdout + res_bob.stderr

    src_bob_token = op_home / ".config" / "swarph" / "bob.peer_token"
    assert src_bob_token.exists()
    assert src_bob_token.stat().st_mode & 0o777 == 0o600

    # Transfer bob.peer_token out of band to new_home (mode 600).
    dst_dir = new_home / ".config" / "swarph"
    dst_dir.mkdir(parents=True, mode=0o700)
    dst_bob_token = dst_dir / "bob.peer_token"
    shutil.copy2(src_bob_token, dst_bob_token)
    dst_bob_token.chmod(0o600)
    assert dst_bob_token.stat().st_mode & 0o777 == 0o600

    # Step 3 (Newcomer): send from bob in new_home.
    res_send = _run_cli_with_home(
        new_home,
        base_env,
        "mesh",
        "send",
        "alice",
        "--as",
        "bob",
        "--gateway",
        url,
        "--kind",
        "fyi",
        "--content",
        "hello from bob",
    )
    assert res_send.returncode == 0, res_send.stdout + res_send.stderr

    # Step 4 (Operator): read alice's inbox and reply in op_home.
    res_inbox = _run_cli_with_home(
        op_home, base_env, "mesh", "inbox", "--as", "alice", "--gateway", url
    )
    assert res_inbox.returncode == 0, res_inbox.stdout + res_inbox.stderr
    assert "hello from bob" in res_inbox.stdout
    match = re.search(r"\bid=(\d+)\b", res_inbox.stdout)
    assert match is not None, f"expected id=<n> in alice inbox output:\n{res_inbox.stdout}"
    msg_id = match.group(1)

    res_reply = _run_cli_with_home(
        op_home,
        base_env,
        "mesh",
        "reply",
        msg_id,
        "--as",
        "alice",
        "--gateway",
        url,
        "--content",
        "hello bob",
    )
    assert res_reply.returncode == 0, res_reply.stdout + res_reply.stderr

    # Step 5 (Newcomer): read bob's inbox in new_home.
    res_bob_inbox = _run_cli_with_home(
        new_home, base_env, "mesh", "inbox", "--as", "bob", "--gateway", url
    )
    assert res_bob_inbox.returncode == 0, res_bob_inbox.stdout + res_bob_inbox.stderr
    assert "hello bob" in res_bob_inbox.stdout


# ── Card #2209 / Obligation #10755: literal loopback HTTP & transport hardening ─

@pytest.mark.parametrize("url,expected_transport", [
    ("http://127.0.0.1:18788", "loopback_http"),
    ("http://127.0.0.2:18788", "loopback_http"),
    ("http://[::1]:18788", "loopback_http"),
    ("https://127.0.0.1:18788", "https"),
    ("https://gateway.example:18788", "https"),
    ("http://100.64.0.1:18788", "tailnet_http"),
    ("http://peer.ts.net.:18788", "tailnet_http"),
])
def test_gateway_classifies_transport(url, expected_transport):
    from swarph_cli.commands import join as join_mod

    _parsed, transport = join_mod._gateway(url, allow_unsafe=False)
    assert transport == expected_transport


@pytest.mark.parametrize("host", [
    "localhost.",
    "localtest.me",
    "0.0.0.0",
    "10.0.0.1",
    "128.0.0.1",
    "127.0.0.1.example.com",
    "127.0.0.1.",
    "127.1",
    "2130706433",
    "0177.0.0.1",
    "0x7f000001",
    "[::ffff:127.0.0.1]",
    "[::1%25lo]",
])
def test_gateway_rejects_non_loopback_and_non_literal_http_without_unsafe(host):
    from swarph_cli.commands import join as join_mod

    with pytest.raises(join_mod.JoinError) as exc_info:
        join_mod._gateway(f"http://{host}:18788", allow_unsafe=False)
    assert exc_info.value.code == "unsafe_http"
    assert "--allow-unsafe-http" in str(exc_info.value)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@pytest.mark.parametrize("host", ["localhost.", "localtest.me", "0.0.0.0", "127.0.0.1.", "127.1", "[::ffff:127.0.0.1]", "[::1%25lo]"])
def test_run_join_rejects_non_literal_loopback_before_http(tmp_path, monkeypatch, capsys, host):
    from swarph_cli.commands import join as join_mod

    def fail_request(*_a, **_kw):
        raise AssertionError("_request must not be called for rejected HTTP gateway")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(join_mod, "_request", fail_request)
    rc = join_mod.run_join([f"http://{host}:18788", "--name", PEER, "--json"])
    cap = capsys.readouterr()
    assert rc == 1
    assert cap.err == ""
    ev = json.loads(cap.out.splitlines()[0])
    assert ev["event"] == "failed"
    assert ev["error"] == "unsafe_http"
    assert "--allow-unsafe-http" in ev["message"]
    assert not (tmp_path / ".config").exists()


def _make_bound_gateway(bind_host: str, ipv6: bool = False):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b""
            body_in = json.loads(raw) if raw else None
            calls.append((self.command, self.path, body_in))
            defaults = {
                "/join/requests": (201, {
                    "request_id": "fixture-request",
                    "device_code": DEVICE,
                    "user_code": "ABCD-EFGH",
                    "expires_in": 900,
                    "interval": 5,
                }),
                "/join/token": (200, {
                    "name": PEER,
                    "peer_token": TOKEN,
                    "witness": WITNESS,
                    "registered_unratified": True,
                }),
                "/whoami": (200, {"peer": PEER}),
                "/join/requests/preview": (200, {
                    "name": PEER,
                    "source": "local socket",
                    "expires_at": 1800000900,
                    "state": "pending",
                }),
                "/join/requests/decision": (200, {"state": "approved"}),
            }
            status, payload_obj = defaults.get(self.path, (404, {"error": "unknown"}))
            payload = json.dumps(payload_obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = _handle

        def log_message(self, *_):
            pass

    if ipv6:
        class V6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6
        server = V6Server((bind_host, 0), Handler)
        url = f"http://[{bind_host}]:{server.server_port}"
    else:
        server = ThreadingHTTPServer((bind_host, 0), Handler)
        url = f"http://{bind_host}:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return server, thread, url, calls


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
@pytest.mark.parametrize("bind_host,ipv6", [
    ("127.0.0.1", False),
    ("127.0.0.2", False),
    ("::1", True),
])
def test_literal_loopback_join_and_approve_report_loopback_transport(tmp_path, monkeypatch, capsys, bind_host, ipv6):
    import argparse
    from swarph_cli.commands import join as join_mod

    try:
        server, thread, url, calls = _make_bound_gateway(bind_host, ipv6=ipv6)
    except OSError:
        pytest.skip(f"loopback address {bind_host} cannot bind on this host")
    try:
        # Text-mode join without --allow-unsafe-http
        text_home = tmp_path / "text_home"
        text_home.mkdir()
        monkeypatch.setenv("HOME", str(text_home))
        monkeypatch.setattr(sys, "stdin", io.StringIO())
        assert join_mod.run_join([url, "--name", PEER]) == 0
        cap = capsys.readouterr()
        assert "local loopback HTTP (this machine only)." in cap.out
        assert "tailnet" not in cap.out.lower()
        assert len(calls) == 3

        # JSON-mode join without --allow-unsafe-http
        calls.clear()
        json_home = tmp_path / "json_home"
        json_home.mkdir()
        monkeypatch.setenv("HOME", str(json_home))
        assert join_mod.run_join([url, "--name", PEER, "--json"]) == 0
        cap = capsys.readouterr()
        assert cap.err == ""
        events = [json.loads(ln) for ln in cap.out.splitlines()]
        assert events[0]["event"] == "code"
        assert events[0]["transport"] == "loopback_http"
        assert events[1]["event"] == "approved"

        # approve_join without --allow-unsafe-http
        calls.clear()
        op_file = tmp_path / "op.token"
        op_file.write_text("O" * 43 + "\n", encoding="utf-8")
        op_file.chmod(0o600)
        monkeypatch.setattr("builtins.input", lambda _prompt="": "yes")
        args = argparse.Namespace(
            code="ABCD-EFGH",
            witness=WITNESS,
            gateway=url,
            token_file=str(op_file),
            allow_unsafe_http=False,
            refuse=False,
        )
        assert join_mod.approve_join(args) == 0
        cap = capsys.readouterr()
        assert "local loopback HTTP (this machine only)." in cap.out
        assert "tailnet" not in cap.out.lower()
        assert [c[:2] for c in calls] == [
            ("POST", "/join/requests/preview"),
            ("POST", "/join/requests/decision"),
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("status", [302, 307])
def test_request_refuses_redirects(status):
    from swarph_cli.commands import join as join_mod

    followed = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            if self.path == "/target":
                followed.append(self.path)
                payload = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(status)
            self.send_header("Location", "/target")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        parsed, _ = join_mod._gateway(f"http://127.0.0.1:{server.server_port}")
        with pytest.raises(join_mod.JoinError) as exc_info:
            join_mod._request(parsed, "POST", "/join/requests", {"name": PEER})
        assert exc_info.value.code == "gateway_error"
        assert "redirect refused" in str(exc_info.value)
        assert followed == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.skipif(os.name == "nt", reason="POSIX credential storage")
def test_request_and_run_join_ignore_proxy_env(tmp_path, gateway):
    url, calls, _, _ = gateway
    proxy_hits = []

    class ProxyTrapHandler(BaseHTTPRequestHandler):
        def _trap(self):
            proxy_hits.append((self.command, self.path))
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = do_CONNECT = _trap

        def log_message(self, *_):
            pass

    proxy = ThreadingHTTPServer(("127.0.0.1", 0), ProxyTrapHandler)
    proxy_thread = threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    proxy_thread.start()
    try:
        proxy_url = f"http://127.0.0.1:{proxy.server_port}"
        env = _env(tmp_path)
        env["HTTP_PROXY"] = proxy_url
        env["HTTPS_PROXY"] = proxy_url
        env["http_proxy"] = proxy_url
        env["https_proxy"] = proxy_url
        res = subprocess.run(
            [sys.executable, "-m", "swarph_cli.main", "join", url, "--name", PEER, "--json"],
            env=env,
            input="",
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert proxy_hits == []
        assert [c[1] for c in calls] == ["/join/requests", "/join/token", "/whoami"]
    finally:
        proxy.shutdown()
        proxy.server_close()
        proxy_thread.join(timeout=2)
