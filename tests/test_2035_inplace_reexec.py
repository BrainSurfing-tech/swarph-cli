"""Card #2035 Part B: channel-serve and mcp-server re-exec in place, while idle, after a new install.

Live legs (a real install under an interactive session) are on the card; these tests guard the gates:
  G1  the exec stamp is honoured only for this pid (exec keeps the pid; a child that inherits env does not)
  G2  the reader holds no hidden bytes: a partial line keeps it non-empty, so no exec
  G3  install detection uses the scanner's mtime rule, waits to settle, and tries each install once
  G4  preflight runs the same argv with stdin at EOF; a failure keeps the old code serving
  G5  channel-serve execs only after initialize, with an empty buffer, while holding the ticker lock;
      the image an exec started resumes polling without a new initialize
  G6  mcp-server never execs with a request in flight; the resumed image serves without initialize
      and tells the host to re-list tools
"""
from __future__ import annotations

import json
import os
import select
import sys
import threading
import time

import pytest

posix_only = pytest.mark.skipif(os.name != "posix", reason="select() on pipes is POSIX only; the feature is off on win32")

from swarph_cli import channel as ch
from swarph_cli import inplace_reexec as rx


class _Watch:
    def __init__(self, ready=True):
        self.calls = 0
        self._ready = ready

    def ready(self):
        self.calls += 1
        return self._ready


def _read_json(fd, timeout=5.0):
    buf = b""
    deadline = time.time() + timeout
    while b"\n" not in buf:
        left = deadline - time.time()
        r, _, _ = select.select([fd], [], [], max(left, 0))
        if not r:
            raise AssertionError(f"no line within {timeout}s; got {buf!r}")
        chunk = os.read(fd, 65536)
        if not chunk:
            raise AssertionError("EOF")
        buf += chunk
    line, _ = buf.split(b"\n", 1)
    return json.loads(line)


# ── G1 stamp ───────────────────────────────────────────────────────────────

def test_stamp_is_honoured_only_for_this_pid():
    me = os.getpid()
    assert rx.own_stamp({rx.STAMP: f"{me}:1765.5:2:9.9.9"}) == {"pid": me, "at": 1765.5, "count": 2, "version": "9.9.9"}
    assert rx.own_stamp({rx.STAMP: f"{me + 1}:1765.5:2:9.9.9"}) is None, "an inherited stamp names the parent"
    for bad in ("", "junk", f"{me}:x:1:v", f"{me}:1.0:y:v", f"{me}:1.0:1"):
        assert rx.own_stamp({rx.STAMP: bad}) is None, bad


def test_enabled_needs_the_flag_exactly():
    assert rx.enabled({rx.ENV_FLAG: "1"}) is (os.name == "posix")
    for v in ("", "0", "true", "yes"):
        assert rx.enabled({rx.ENV_FLAG: v}) is False


# ── G2 reader ──────────────────────────────────────────────────────────────

@posix_only
def test_line_reader_reports_partial_lines_and_eof():
    r, w = os.pipe()
    try:
        lr = rx.LineReader(r)
        assert lr.poll(0.05) == [] and lr.empty
        os.write(w, b'{"a":1}\n{"b"')
        assert lr.poll(1.0) == [b'{"a":1}'] and not lr.empty, "half a line is held: never exec over it"
        os.write(w, b':2}\n\n')
        assert lr.poll(1.0) == [b'{"b":2}'] and lr.empty
        os.write(w, b'{"tail":3}')
        os.close(w)
        w = None
        got = lr.poll(1.0) + lr.poll(1.0)
        assert got == [b'{"tail":3}'] and lr.eof
    finally:
        os.close(r)
        if w is not None:
            os.close(w)


# ── G3 install watch ───────────────────────────────────────────────────────

def test_source_mtime_ignores_pycache_and_pyc(tmp_path):
    (tmp_path / "a.py").write_text("x")
    os.utime(tmp_path / "a.py", (100, 100))
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.cpython-314.pyc").write_text("c")
    (tmp_path / "b.pyc").write_text("c")
    assert rx.newest_source_mtime(tmp_path) == 100
    assert rx.newest_source_mtime(tmp_path / "missing") is None


def test_install_watch_settles_and_tries_each_install_once(tmp_path, monkeypatch):
    src = tmp_path / "x.py"
    src.write_text("old")
    os.utime(src, (1000, 1000))
    now = [5000.0]
    tries = []
    verdict = [False]
    w = rx.InstallWatch(tmp_path, clock=lambda: now[0], preflight=lambda: (tries.append(1), (verdict[0], "boom"))[1])

    def tick(dt=rx.CHECK_S):
        now[0] += dt
        return w.ready()

    assert w.ready() is False and tries == [], "no new install"
    os.utime(src, (2000, 2000))                       # install lands
    assert tick() is False, "first sight starts the settle clock"
    assert tick(rx.SETTLE_S - 1) is False and tries == [], "still settling"
    assert tick(rx.CHECK_S) is False and tries == [1], "settled: preflight ran and failed"
    assert tick() is False and tick() is False and tries == [1], "a failed install is not retried"
    os.utime(src, (3000, 3000))                       # the next install
    verdict[0] = True
    assert tick() is False
    assert tick(rx.SETTLE_S) is True and tries == [1, 1]
    assert tick() is False and tick(rx.SETTLE_S) is False, "one exec attempt per install"


def test_install_watch_throttles_checks(tmp_path):
    (tmp_path / "x.py").write_text("x")
    now = [0.0]
    calls = []
    w = rx.InstallWatch(tmp_path, clock=lambda: now[0], preflight=lambda: (True, ""))
    orig = rx.newest_source_mtime
    try:
        rx.newest_source_mtime = lambda root: calls.append(1) or orig(root)
        w.ready()
        now[0] += 1
        w.ready()
        assert len(calls) == 1, "the tree walk runs at most every CHECK_S"
    finally:
        rx.newest_source_mtime = orig


# ── G4 preflight + exec ────────────────────────────────────────────────────

_CHILD_OK = ("import os,sys; ok = sys.stdin.read()=='' and 'SWARPH_EXEC_STAMP' not in os.environ"
             " and os.environ.get('SWARPH_REEXEC_PREFLIGHT') == str(os.getppid());"
             " print('swarph-inplace-reexec-handoff/1 x 0.0') if ok else None; sys.exit(0 if ok else 5)")


def test_preflight_runs_with_stdin_at_eof_and_reports_failure(monkeypatch):
    monkeypatch.setenv(rx.STAMP, f"{os.getpid()}:1:1:v")
    ok, why = rx.run_preflight([sys.executable, "-c", _CHILD_OK])
    assert (ok, why) == (True, "")
    ok, why = rx.run_preflight([sys.executable, "-c", "import sys; sys.exit(0)"])
    assert ok is False and why.startswith("no hand-off marker"), "an install without the hand-off is refused"
    ok, why = rx.run_preflight([sys.executable, "-c", "import sys; print('ImportError: no module x', file=sys.stderr); sys.exit(3)"])
    assert ok is False and why == "exit 3: ImportError: no module x"
    ok, why = rx.run_preflight([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.3)
    assert (ok, why) == (False, "TimeoutExpired")


def test_preflight_mode_needs_the_parent_pid(monkeypatch):
    monkeypatch.setenv(rx.PREFLIGHT, str(os.getppid()))
    assert rx.preflight_requested() is True
    monkeypatch.setenv(rx.PREFLIGHT, str(os.getpid()))
    assert rx.preflight_requested() is False, "a leaked value never makes a real server exit"
    monkeypatch.delenv(rx.PREFLIGHT)
    assert rx.preflight_requested() is False


def test_channel_main_answers_preflight_before_any_state(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(rx.PREFLIGHT, str(os.getppid()))
    for k, v in {"SWARPH_STATE": str(tmp_path), "SWARPH_SELF": "c1", "SWARPH_CHANNEL": "dev",
                 "SWARPH_CHANNEL_CELL": "c1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(ch, "serve", lambda chan: pytest.fail("preflight must not serve"))
    assert ch.main([]) == 0
    assert capsys.readouterr().out.startswith(rx.HANDOFF_MARKER + " channel-serve ")
    assert list(tmp_path.iterdir()) == [], "no cursor, lock or heartbeat written"


def test_exec_in_place_stamps_pid_time_count_and_version(monkeypatch):
    seen = {}
    monkeypatch.setattr(rx.os, "execve", lambda path, argv, env: seen.update(path=path, argv=argv, env=env))
    monkeypatch.setattr(rx, "_installed_version", lambda: "0.89.99")
    monkeypatch.setattr(rx.sys, "orig_argv", ["/usr/bin/python3", "/x/bin/swarph", "mcp-server"])
    monkeypatch.setenv(rx.STAMP, f"{os.getpid()}:1.0:4:0.89.98")
    before = time.time()
    rx.exec_in_place()
    assert seen["path"] == sys.executable and seen["argv"] == ["/usr/bin/python3", "/x/bin/swarph", "mcp-server"]
    stamp = rx.own_stamp(seen["env"])
    assert stamp["count"] == 5 and stamp["version"] == "0.89.99" and stamp["at"] >= before - 1
    monkeypatch.setenv(rx.STAMP, f"{os.getpid() + 1}:1.0:4:v")      # inherited, not ours
    rx.exec_in_place()
    assert rx.own_stamp(seen["env"])["count"] == 1


def test_exec_failure_keeps_serving(monkeypatch, capsys):
    def boom(*a):
        raise OSError(2, "No such file")
    monkeypatch.setattr(rx.os, "execve", boom)
    rx.exec_in_place()                                   # returns
    assert "in-place reexec failed" in capsys.readouterr().err


# ── G5 channel-serve ───────────────────────────────────────────────────────

INIT = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})


def _run_channel(monkeypatch, lines_then_close, *, stamp_pid=None, polling=True, watch=None):
    if stamp_pid is not None:
        monkeypatch.setenv(rx.STAMP, f"{stamp_pid}:1:1:v")
    else:
        monkeypatch.delenv(rx.STAMP, raising=False)
    lock = threading.Lock()
    initialized, started = threading.Event(), threading.Event()
    execs, handled = [], []

    def on_line(raw):
        handled.append(raw)
        try:   # the shipped handle_line ignores what does not parse; so does this stand-in
            msg = json.loads(raw)
        except ValueError:
            return
        if msg.get("method") == "initialize":
            initialized.set()
            if polling:
                started.set()

    monkeypatch.setattr(rx, "exec_in_place", lambda: execs.append(lock.locked()))
    r, w = os.pipe()
    t = threading.Thread(target=ch._serve_reexecable, args=(on_line, lock, initialized, started, polling),
                         kwargs={"fd": r, "watch": watch or _Watch()}, daemon=True)
    t.start()
    try:
        lines_then_close(w, execs)
    finally:
        os.close(w)
        t.join(5)
        os.close(r)
    assert not t.is_alive()
    return execs, handled, initialized, started


@posix_only
def test_channel_never_execs_before_initialize(monkeypatch):
    def drive(w, execs):
        time.sleep(1.3)
    execs, _, _, _ = _run_channel(monkeypatch, drive)
    assert execs == []


@posix_only
def test_channel_execs_after_initialize_holding_the_lock(monkeypatch):
    def drive(w, execs):
        os.write(w, (INIT + "\n").encode())
        deadline = time.time() + 4
        while not execs and time.time() < deadline:
            time.sleep(0.05)
    execs, handled, _, _ = _run_channel(monkeypatch, drive)
    assert handled == [INIT]
    assert execs and execs[0] is True, "exec runs under the ticker lock"


@posix_only
def test_channel_never_execs_over_a_partial_line(monkeypatch):
    def drive(w, execs):
        os.write(w, (INIT + "\n").encode() + b'{"jsonrpc":"2.0","id":2,')
        time.sleep(1.5)
        assert execs == []
    _run_channel(monkeypatch, drive)


@posix_only
def test_channel_resumes_polling_after_in_place_exec_without_initialize(monkeypatch):
    def drive(w, execs):
        time.sleep(0.2)
    _, handled, initialized, started = _run_channel(monkeypatch, drive, stamp_pid=os.getpid(), watch=_Watch(False))
    assert handled == [] and initialized.is_set() and started.is_set()


@posix_only
def test_channel_ignores_an_inherited_stamp(monkeypatch):
    def drive(w, execs):
        time.sleep(0.2)
    _, _, initialized, started = _run_channel(monkeypatch, drive, stamp_pid=os.getpid() + 1, watch=_Watch(False))
    assert not initialized.is_set() and not started.is_set()


def test_channel_serve_dispatches_by_the_flag(monkeypatch):
    called = []
    monkeypatch.setattr(ch, "_serve_reexecable", lambda *a, **k: called.append(a))
    monkeypatch.setattr(ch, "channel_serves", lambda: False)
    import io
    monkeypatch.setattr(ch.sys, "stdin", io.StringIO(""))
    monkeypatch.delenv(rx.ENV_FLAG, raising=False)
    ch.serve(object())
    assert called == [], "default off: the old stdin loop"
    monkeypatch.setenv(rx.ENV_FLAG, "1")
    ch.serve(object())
    assert len(called) == (1 if os.name == "posix" else 0)


# ── G6 mcp-server ──────────────────────────────────────────────────────────

ms = pytest.importorskip("swarph_cli.commands.mcp_server")
pytest.importorskip("mcp")
anyio = pytest.importorskip("anyio")


def _run_mcp(monkeypatch, *, stamp_pid=None, watch=None):
    if stamp_pid is not None:
        monkeypatch.setenv(rx.STAMP, f"{stamp_pid}:1:1:v")
    else:
        monkeypatch.delenv(rx.STAMP, raising=False)
    execs = []
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    t = threading.Thread(target=anyio.run, args=(ms._serve_reexecable, in_r, out_w, watch or _Watch()), daemon=True)
    return execs, (in_r, in_w, out_r, out_w), t


def _send(fd, obj):
    os.write(fd, (json.dumps(obj) + "\n").encode())


def _close(fds, t):
    in_r, in_w, out_r, out_w = fds
    os.close(in_w)
    t.join(10)
    for fd in (in_r, out_r, out_w):
        os.close(fd)
    assert not t.is_alive()


@posix_only
def test_mcp_fresh_session_declares_list_changed_and_execs_only_when_idle(monkeypatch):
    execs, fds, t = _run_mcp(monkeypatch)
    in_r, in_w, out_r, out_w = fds
    states = []
    real_cls = ms._ReexecStdio

    class Spy(real_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            states.append(self)
    monkeypatch.setattr(ms, "_ReexecStdio", Spy)
    monkeypatch.setattr(rx, "exec_in_place", lambda: execs.append((states[0].idle(), set(states[0].inflight))))
    t.start()
    try:
        _send(in_w, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}})
        init = _read_json(out_r)
        assert init["result"]["capabilities"]["tools"]["listChanged"] is True
        time.sleep(1.3)
        assert execs == [], "no exec before notifications/initialized"
        _send(in_w, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send(in_w, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = _read_json(out_r)
        assert tools["id"] == 2 and tools["result"]["tools"]
        deadline = time.time() + 4
        while not execs and time.time() < deadline:
            time.sleep(0.05)
        assert execs and execs[0] == (True, set()), "exec only with zero requests in flight"
    finally:
        _close(fds, t)


def test_mcp_inflight_counting():
    io_ = ms._ReexecStdio(0, 1, _Watch(), initialized=True)
    assert io_.idle()
    io_.note_incoming(b'{"jsonrpc":"2.0","id":"a7","method":"tools/call","params":{}}')
    io_.note_incoming(b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{}}')
    assert io_.inflight == {'"a7"'} and not io_.idle()
    io_.write_now = lambda text: None
    anyio.run(io_.write, '{"jsonrpc":"2.0","id":7,"result":{}}\n')
    assert not io_.idle(), "a response to another id does not clear it"
    anyio.run(io_.write, '{"jsonrpc":"2.0","id":"a7","result":{}}\n')
    assert io_.idle(), "the response clears it"
    io_.note_incoming(b"not json")
    assert io_.idle()


@posix_only
def test_mcp_resumed_image_serves_without_initialize_and_asks_for_a_relist(monkeypatch):
    execs, fds, t = _run_mcp(monkeypatch, stamp_pid=os.getpid(), watch=_Watch(False))
    in_r, in_w, out_r, out_w = fds
    t.start()
    try:
        assert _read_json(out_r) == {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        _send(in_w, {"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
        reply = _read_json(out_r)
        assert reply["id"] == 9 and "error" not in reply
        names = {tool["name"] for tool in reply["result"]["tools"]}
        assert "swarph_dm_unread" in names
    finally:
        _close(fds, t)


def test_mcp_preflight_answers_and_serves_nothing(monkeypatch, capsys):
    monkeypatch.setenv(rx.PREFLIGHT, str(os.getppid()))
    monkeypatch.setattr(ms.mcp, "run", lambda *a, **k: pytest.fail("preflight must not serve"))
    assert ms.run_mcp_server([]) == 0
    assert capsys.readouterr().out.startswith(rx.HANDOFF_MARKER + " mcp-server ")


@posix_only
def test_mcp_never_execs_with_a_request_in_flight(monkeypatch):
    """G6 refusal: the watch says ready, the pipe is quiet, but one request has no response yet."""
    execs = []
    monkeypatch.setattr(rx, "exec_in_place", lambda: execs.append(1))
    r, w = os.pipe()
    watch = _Watch(True)
    io_ = ms._ReexecStdio(r, 1, watch, initialized=True)
    io_.inflight.add('"busy"')

    async def consume():
        with anyio.move_on_after(2.5):
            async for _ in io_.reader():
                pass
    try:
        anyio.run(consume)
    finally:
        os.close(w)
        os.close(r)
    assert execs == [] and watch.calls == 0, "never consulted, never exec'd, while a request is in flight"


def test_mcp_old_sdk_fails_the_preflight_and_ignores_the_flag(monkeypatch, capsys):
    """An SDK whose Server.run has no stateless= (older than pyproject allows) cannot resume, so the
    preflight refuses it and a fresh start with the flag on serves the old way instead of failing."""
    monkeypatch.setattr(ms, "_sdk_can_resume", lambda: False)
    monkeypatch.setenv(rx.PREFLIGHT, str(os.getppid()))
    assert ms.run_mcp_server([]) == 1
    out = capsys.readouterr()
    assert rx.HANDOFF_MARKER not in out.out and "no stateless=" in out.err
    monkeypatch.delenv(rx.PREFLIGHT)
    monkeypatch.setenv(rx.ENV_FLAG, "1")
    ran = []
    monkeypatch.setattr(ms.mcp, "run", lambda *a, **k: ran.append(1))
    assert ms.run_mcp_server([]) == 0 and ran == [1]
    err = capsys.readouterr().err
    if os.name == "posix":
        assert "ignored" in err
    else:
        # in-place reexec is off on this system, so the flag is not consulted
        assert "ignored" not in err


def test_mcp_installed_sdk_can_resume():
    assert ms._sdk_can_resume() is True
