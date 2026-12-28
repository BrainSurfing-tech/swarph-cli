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

    proc = _spawn_join(tmp_path, url, "--name", PEER, "--allow-unsafe-http")
    try:
        assert entered.wait(timeout=3.0), "subprocess never reached /join/token"
        line = _read_line_with_timeout(proc.stdout, timeout=2.0)
        assert line is not None and "Code: ABCD-EFGH" in line, (
            f"expected flushed 'Code: ABCD-EFGH' before /join/token released, got {line!r}"
        )
        release.set()
        rest_out, err = proc.communicate(timeout=5.0)
        assert proc.returncode == 0, err
        assert TOKEN not in line + rest_out + err
        assert DEVICE not in line + rest_out + err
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

    def leaky_request(u, method, path, body=None, token=None, timeout=15):
        if path == "/whoami":
            raise join_mod.JoinError(f"bad token={TOKEN} device={DEVICE}", code="gateway_error")
        return real_request(u, method, path, body=body, token=token, timeout=timeout)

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

    proc = _spawn_join(tmp_path, url + "/", "--name", PEER, "--allow-unsafe-http", "--json")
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
            "transport": "unsafe_http",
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
