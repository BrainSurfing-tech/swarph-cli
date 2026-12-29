"""grok-leader DM sink (card #2060 step 2, build row #9465).

The monitor injects a DM batch into a cell's live grok TUI through the TUI's
shared leader over ACP: initialize, session/load of the ONE live session
pinned from grok's active_sessions.json, session/prompt, then detach. Every
refusal is NAMED. A scripted fake leader stands in for `grok agent --leader
... stdio`.

Run: venv/bin/python -m pytest tests/test_2060_grok_leader_sink.py -v
"""
import json
import os
import re
import stat
import sys
import time

import pytest
from pathlib import Path

from swarph_cli.commands import mesh
from swarph_cli.scripts import wake_watchdog

# /proc/<pid> is how the leader check reads sockets and start ticks. macOS and
# Windows have no such directory, so the ss line is never reached.
_needs_proc = pytest.mark.skipif(
    not os.path.isdir(f"/proc/{os.getpid()}/fd"),
    reason="reading a process start tick or its sockets needs /proc/<pid>, which this system does not have",
)
# The stand-in leader is a shebang script. Windows CreateProcess rejects it
# (WinError 193). A real grok client on Windows is an executable image.
_needs_shebang_client = pytest.mark.skipif(
    os.name == "nt",
    reason="Windows cannot execute the shebang stand-in for the grok leader client (WinError 193); the client is an executable image",
)

FAKE_LEADER = r'''
import json, os, sys, time
mode = os.environ.get("FAKE_GROK_MODE", "ok")
log = open(os.environ["FAKE_GROK_LOG"], "a")
log.write(json.dumps({"argv": sys.argv[1:], "home": os.environ.get("HOME"),
                      "cwd": os.getcwd()}) + "\n"); log.flush()
def out(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def close_output_then_exit(code, after):
    os.close(1)  # the reader sees the end now, the exit code comes later
    time.sleep(after)
    os._exit(code)
for line in sys.stdin:
    m = json.loads(line)
    log.write(json.dumps(m) + "\n"); log.flush()
    meth, mid = m.get("method"), m.get("id")
    if meth is None:
        continue  # a response to our own request
    if mode == "hang":
        continue
    if meth == "initialize":
        if mode == "exit_after_init":
            sys.exit(3)
        if mode == "late_exit_after_init":
            close_output_then_exit(3, 0.4)
        if mode == "nonobject":
            sys.stdout.write("[1, 2]\n"); sys.stdout.flush()
            continue
        if mode == "bool_id":
            out({"jsonrpc": "2.0", "id": True, "result": {}})  # True == 1 in Python
            continue
        if mode == "no_jsonrpc":
            out({"id": mid, "result": {}})
            continue
        out({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif meth == "session/load":
        if mode == "perm":
            out({"jsonrpc": "2.0", "id": 99, "method": "session/request_permission",
                 "params": {"sessionId": m["params"]["sessionId"]}})
        if mode == "load_error":
            out({"jsonrpc": "2.0", "id": mid,
                 "error": {"code": -32002, "message": "Session not found"}})
        elif mode == "load_error_str":
            out({"jsonrpc": "2.0", "id": mid, "error": "Session not found"})
        else:
            out({"jsonrpc": "2.0", "id": mid, "result": {}})
        if mode == "noread":
            time.sleep(30)  # stop reading stdin: the prompt write must block
    elif meth == "session/prompt":
        sid = m["params"]["sessionId"]
        text = m["params"]["prompt"][0]["text"]
        if mode == "prompt_error":
            out({"jsonrpc": "2.0", "id": mid,
                 "error": {"code": -32000, "message": "busy"}})
        elif mode == "exit_after_prompt":
            sys.exit(23)  # wrote nothing back: no admission, no turn
        elif mode == "late_exit_after_prompt":
            close_output_then_exit(23, 0.4)
        elif mode == "closed_but_alive":
            close_output_then_exit(23, 30)
        elif mode == "silent":
            pass  # alive, but never admits the prompt
        elif mode == "foreign_only":
            out({"jsonrpc": "2.0", "method": "_x.ai/queue/changed", "params": {
                "sessionId": "other", "entries": [{"kind": "prompt", "text": text}]}})
        elif mode == "echo":
            half = len(text) // 2  # the whole text, in two chunks
            for part in (text[:half], text[half:]):
                out({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": sid, "update": {"sessionUpdate": "user_message_chunk",
                    "content": {"type": "text", "text": part}}}})
        elif mode == "chunk_env":
            out({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {"sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": os.environ["FAKE_GROK_CHUNK"]}}}})
            sys.exit(0)
        elif mode == "queue_env":
            out({"jsonrpc": "2.0", "method": "_x.ai/queue/changed", "params": {
                "sessionId": sid, "entries": [{"kind": "prompt", "position": 0,
                "text": os.environ["FAKE_GROK_QTEXT"]}]}})
        elif mode == "bare_response":
            out({"jsonrpc": "2.0", "id": mid})
        elif mode == "prompt_error_array":
            out({"jsonrpc": "2.0", "id": mid, "error": [1]})
        elif mode == "result_null":
            out({"jsonrpc": "2.0", "id": mid, "result": None})
        elif mode == "prompt_error_strcode":
            out({"jsonrpc": "2.0", "id": mid, "error": {"code": "x", "message": "m"}})
        elif mode == "deep":
            sys.stdout.write("[" * 200000 + "]" * 200000 + "\n"); sys.stdout.flush()
        elif mode == "running_only":
            out({"jsonrpc": "2.0", "method": "_x.ai/queue/changed", "params": {
                "sessionId": sid, "entries": [], "runningText": text}})
        elif mode in ("helper", "helper_ignores_term"):
            import subprocess
            d = os.path.dirname(os.environ["FAKE_GROK_LOG"])
            ready = os.path.join(d, "helper.ready")
            h = subprocess.Popen(["sleep", "30"] if mode == "helper" else [
                sys.executable, "-c", "import signal, sys, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "open(sys.argv[1], 'w').write('1'); time.sleep(30)", ready])
            open(os.path.join(d, "helper.pid"), "w").write(str(h.pid))
            if mode != "helper":  # admit only once SIGTERM is really ignored
                for _ in range(200):
                    if os.path.exists(ready):
                        break
                    time.sleep(0.02)
            out({"jsonrpc": "2.0", "method": "_x.ai/queue/changed", "params": {
                "sessionId": sid, "entries": [{"kind": "prompt", "text": text}]}})
        else:
            # ok: a foreign session's frame first (must not count), then the
            # leader queues OUR prompt; the turn runs on after the detach
            out({"jsonrpc": "2.0", "method": "_x.ai/queue/changed", "params": {
                "sessionId": "other", "entries": [{"kind": "prompt", "text": text}]}})
            out({"jsonrpc": "2.0", "method": "_x.ai/queue/changed", "params": {
                "sessionId": sid, "entries": [{"kind": "prompt", "text": text,
                                                "position": 0}]}})
'''


@pytest.fixture()
def cell(tmp_path, monkeypatch):
    """A cell grok home with a leader socket, one live session and a fake grok."""
    home = tmp_path / "cellhome"
    gh = home / ".grok"
    gh.mkdir(parents=True)
    (gh / "leader.sock").write_text("")  # existence is all the sink checks
    (gh / "active_sessions.json").write_text(json.dumps([
        {"session_id": "sess-live", "pid": 4242, "pid_start": 777,
         "cwd": str(tmp_path), "opened_at": "2026-12-17T06:00:00Z"},
    ]))
    fake = tmp_path / "grok"
    fake.write_text(f"#!{sys.executable}\n{FAKE_LEADER}")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_GROK_LOG", str(log))
    monkeypatch.setenv("FAKE_GROK_MODE", "ok")
    # The TUI-owned-leader check reads /proc; its own tests are below.
    monkeypatch.setattr(mesh, "_grok_tui_leader", lambda home, pid: ((777001, 5), ""))
    monkeypatch.setattr(mesh, "_grok_client_bound", lambda home, pid, leader: (True, ""))

    class Cell:
        pass

    c = Cell()
    c.home, c.grok_home, c.fake, c.log, c.cwd = home, gh, str(fake), log, str(tmp_path)
    c.ticks = lambda pid: 777 if pid == 4242 else None
    return c


def _send(c, text="DM body", **kw):
    kw.setdefault("_admit", 1.0)
    return mesh._grok_leader_send(str(c.grok_home), text, _which=lambda n: c.fake,
                                  _start_ticks=c.ticks, **kw)


def _requests(c):
    rows = [json.loads(l) for l in c.log.read_text().splitlines()]
    return rows[0], [r for r in rows[1:] if "method" in r]


# --- parse_sink and watchdog ---------------------------------------------

def test_parse_sink_grok_leader_needs_home():
    with pytest.raises(mesh.MonitorSinkError):
        mesh.parse_sink("grok-leader:")


def test_parse_sink_grok_leader_names_home():
    sink = mesh.parse_sink("grok-leader:/h/.grok")
    assert isinstance(sink, mesh.GrokLeaderSink)
    assert sink.name == "grok-leader:/h/.grok"
    assert sink.is_push is True


def test_watchdog_counts_grok_leader_as_push_sink():
    assert wake_watchdog._is_push_sink("grok-leader:/h/.grok")
    assert not wake_watchdog._is_push_sink("grok-leader:")


# --- session pinning ------------------------------------------------------

def test_live_session_pinned_by_pid_and_start(cell):
    assert mesh._grok_live_session(cell.grok_home, _start_ticks=cell.ticks) == (
        "sess-live", cell.cwd, "")


def test_recycled_pid_is_not_live(cell):
    sid, _, why = mesh._grok_live_session(cell.grok_home,
                                          _start_ticks=lambda pid: 778)
    assert sid is None and "no live session" in why


def test_two_live_sessions_refused(cell):
    rows = json.loads((cell.grok_home / "active_sessions.json").read_text())
    rows.append(dict(rows[0], session_id="sess-two"))
    (cell.grok_home / "active_sessions.json").write_text(json.dumps(rows))
    sid, _, why = mesh._grok_live_session(cell.grok_home, _start_ticks=cell.ticks)
    assert sid is None and "2 live sessions" in why and "refusing to guess" in why


def test_missing_registry_named(tmp_path):
    sid, _, why = mesh._grok_live_session(tmp_path)
    assert sid is None and "missing" in why


@_needs_proc
def test_proc_start_ticks_reads_own_process():
    raw = open(f"/proc/{os.getpid()}/stat").read()
    want = int(raw.rsplit(")", 1)[1].split()[19])
    assert mesh._proc_start_ticks(os.getpid()) == want
    assert mesh._proc_start_ticks(2 ** 31 - 2) is None


# --- the send -------------------------------------------------------------

@_needs_shebang_client
def test_success_runs_initialize_load_prompt_and_detaches(cell):
    t0 = time.monotonic()
    assert _send(cell, "full DM body") == (True, "")
    assert time.monotonic() - t0 < 10
    start, reqs = _requests(cell)
    assert [r["method"] for r in reqs] == ["initialize", "session/load",
                                           "session/prompt"]
    assert reqs[1]["params"] == {"sessionId": "sess-live", "cwd": cell.cwd,
                                 "mcpServers": []}
    (block,) = reqs[2]["params"]["prompt"]
    assert block["type"] == "text" and block["text"].startswith("full DM body\n\n")
    assert re.fullmatch(r"full DM body\n\n\[swarph delivery [0-9a-f]{16}\]", block["text"])
    assert start["argv"] == ["agent", "--leader", "--leader-socket",
                             str(cell.grok_home / "leader.sock"), "stdio"]
    assert start["home"] == str(cell.home)  # the cell's home, not the monitor's


def test_socket_missing_named(cell):
    (cell.grok_home / "leader.sock").unlink()
    ok, why = _send(cell)
    assert not ok and "leader socket" in why and "--sandbox" in why
    assert not cell.log.exists()  # nothing was launched


def test_no_live_session_named(cell):
    ok, why = mesh._grok_leader_send(str(cell.grok_home), "x",
                                     _which=lambda n: cell.fake,
                                     _start_ticks=lambda pid: None)
    assert not ok and "no live session" in why


def test_missing_binary_named(cell):
    ok, why = mesh._grok_leader_send(str(cell.grok_home), "x",
                                     _which=lambda n: None, _start_ticks=cell.ticks)
    assert (ok, why) == (False, "grok binary not found on PATH")


@_needs_shebang_client
def test_load_error_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "load_error")
    ok, why = _send(cell)
    assert not ok and "session/load sess-live refused" in why
    assert "Session not found" in why
    assert [r["method"] for r in _requests(cell)[1]] == ["initialize", "session/load"]


@_needs_shebang_client
def test_prompt_refusal_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "prompt_error")
    ok, why = _send(cell)
    assert not ok and "session/prompt refused" in why and "busy" in why


@_needs_shebang_client
def test_hang_times_out_within_bound(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "hang")
    t0 = time.monotonic()
    ok, why = _send(cell, _timeout=1.5)
    assert not ok and "initialize timed out" in why
    assert time.monotonic() - t0 < 1.5 + 6  # timeout plus the terminate wait


@_needs_shebang_client
def test_client_exit_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "exit_after_init")
    ok, why = _send(cell)
    assert not ok and "initialize: leader client exited" in why


@_needs_shebang_client
def test_agent_permission_request_is_cancelled_and_flow_continues(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "perm")
    assert _send(cell) == (True, "")
    rows = [json.loads(l) for l in cell.log.read_text().splitlines()[1:]]
    answer = [r for r in rows if r.get("id") == 99 and "method" not in r]
    assert answer and answer[0]["result"] == {"outcome": {"outcome": "cancelled"}}


# --- plan-review #9467: admission proof, bounded writes, frame validation --

@_needs_shebang_client
def test_f1_exit_after_prompt_is_uncertain_not_delivered(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "exit_after_prompt")
    ok, why = _send(cell)
    assert ok is None and why.startswith("uncertain:")
    assert "exited" in why and "rc=23" in why


@_needs_shebang_client
@pytest.mark.parametrize("mode, verdict, words", [
    ("late_exit_after_init", False, "initialize: leader client exited (rc=3)"),
    ("late_exit_after_prompt", None, "uncertain: leader client exited (rc=23)"),
])
def test_2221_exit_code_that_comes_after_the_output_ends_is_named(
        cell, monkeypatch, mode, verdict, words):
    monkeypatch.setenv("FAKE_GROK_MODE", mode)
    ok, why = _send(cell)
    assert ok is verdict and words in why


@_needs_shebang_client
@pytest.mark.parametrize("wait, timeout", [(0.3, 60.0), (60.0, 1.5)])
def test_2221_a_client_that_never_exits_is_not_waited_for_past_the_limit(
        cell, monkeypatch, wait, timeout):
    monkeypatch.setenv("FAKE_GROK_MODE", "closed_but_alive")
    monkeypatch.setattr(mesh, "_GROK_LEADER_EXIT_WAIT_S", wait)
    t0 = time.monotonic()
    ok, why = _send(cell, _timeout=timeout)
    assert ok is None and why.startswith("uncertain:") and "rc=None" in why
    assert time.monotonic() - t0 < min(wait, timeout) + 6  # plus the terminate wait


@_needs_shebang_client
def test_f1_no_admission_in_window_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "silent")
    t0 = time.monotonic()
    ok, why = _send(cell, _admit=0.5)
    assert ok is None and "no admission of the prompt" in why
    assert time.monotonic() - t0 < 0.5 + 6


@_needs_shebang_client
def test_f1_foreign_session_frame_does_not_count_as_admission(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "foreign_only")
    ok, why = _send(cell, _admit=0.5)
    assert ok is None and "no admission of the prompt" in why


@_needs_shebang_client
def test_f1_user_message_echo_counts_as_admission(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "echo")
    assert _send(cell, "x" * 120) == (True, "")


@_needs_shebang_client
def test_f2_blocked_prompt_write_is_bounded_and_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "noread")
    t0 = time.monotonic()
    ok, why = _send(cell, "y" * 2_000_000, _timeout=1.5)
    took = time.monotonic() - t0
    assert ok is None and "write timed out" in why
    assert took < 1.5 + 6  # deadline plus the kill-and-reap


@_needs_shebang_client
def test_f3_non_object_frame_is_a_named_protocol_error(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "nonobject")
    ok, why = _send(cell)
    assert ok is False and "initialize: protocol error: non-object frame list" in why


@_needs_shebang_client
def test_f3_non_object_error_member_is_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "load_error_str")
    ok, why = _send(cell)
    # before the prompt nothing was injected: a named failure, safe to retry
    assert ok is False and "session/load sess-live: protocol error" in why
    assert "malformed error member" in why


# --- plan-review #9476: attempt-unique correlation, response shape ---------

def _two_muse_prompts():
    a = mesh.MuseSink("s")._prompt([_dm(101, "first body")])
    b = mesh.MuseSink("s")._prompt([_dm(102, "a different second body")])
    assert a != b and a[:45] == b[:45]  # the shared generic header
    return a, b


@_needs_shebang_client
def test_f1r2_other_prompts_header_chunk_is_not_admission(cell, monkeypatch):
    a, b = _two_muse_prompts()
    monkeypatch.setenv("FAKE_GROK_MODE", "chunk_env")
    monkeypatch.setenv("FAKE_GROK_CHUNK", b[:45])
    ok, why = _send(cell, a)
    assert ok is None and why.startswith("uncertain:")


@_needs_shebang_client
def test_f1r2_stale_queue_entry_of_an_earlier_attempt_is_not_admission(cell, monkeypatch):
    a, _ = _two_muse_prompts()
    monkeypatch.setenv("FAKE_GROK_MODE", "queue_env")
    monkeypatch.setenv("FAKE_GROK_QTEXT", a + "\n\n[swarph delivery 0000000000000000]")
    ok, why = _send(cell, a, _admit=0.5)
    assert ok is None and "no admission of the prompt" in why


@_needs_shebang_client
def test_f1r2_each_attempt_gets_its_own_nonce(cell):
    assert _send(cell, "same body") == (True, "")
    assert _send(cell, "same body") == (True, "")
    prompts = [r["params"]["prompt"][0]["text"]
               for r in (json.loads(l) for l in cell.log.read_text().splitlines())
               if r.get("method") == "session/prompt"]
    assert len(prompts) == 2 and prompts[0] != prompts[1]


@_needs_shebang_client
def test_f3r2_matching_id_with_neither_result_nor_error_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "bare_response")
    ok, why = _send(cell)
    assert ok is None and "neither or both result and error" in why


@_needs_shebang_client
def test_f3r2_malformed_error_after_prompt_is_uncertain_not_refusal(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "prompt_error_array")
    ok, why = _send(cell)
    assert ok is None and "malformed error member" in why


@_needs_shebang_client
def test_f3r2_non_object_prompt_result_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "result_null")
    ok, why = _send(cell)
    assert ok is None and "not an object" in why


@_needs_shebang_client
def test_f3r2_bool_id_does_not_match_request_one(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "bool_id")
    ok, why = _send(cell, _timeout=1.0)
    assert ok is False and "initialize timed out" in why


@_needs_shebang_client
def test_f3r2_response_without_jsonrpc_version_is_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "no_jsonrpc")
    ok, why = _send(cell)
    assert ok is False and "initialize: protocol error" in why and "jsonrpc 2.0" in why


# --- plan-review #9477: a started prompt write that errors is UNCERTAIN ---

class _FlushBreaksOnPrompt:
    """In-process client double: answers initialize and session/load, then
    write() takes the WHOLE nonce-bearing session/prompt frame and flush()
    raises BrokenPipeError, before any admission evidence (gpt-lc's #9477)."""

    def __init__(self):
        import queue
        self.out, self.frames, self.launched = queue.Queue(), [], 0
        outer = self

        class _In:
            def write(self, data):
                outer.frames.append(json.loads(data))

            def flush(self):
                m = outer.frames[-1]
                if m.get("method") == "session/prompt":
                    raise BrokenPipeError(32, "Broken pipe")
                outer.out.put(json.dumps({"jsonrpc": "2.0", "id": m["id"],
                                          "result": {}}) + "\n")

            def close(self):
                outer.out.put(None)

        class _Out:
            def __iter__(self):
                while True:
                    line = outer.out.get()
                    if line is None:
                        return
                    yield line

        self.stdin, self.stdout = _In(), _Out()

    def __call__(self, *a, **k):  # the _popen seam
        self.launched += 1
        return self

    def poll(self):
        return 0

    def terminate(self):
        self.out.put(None)

    kill = terminate

    def wait(self, timeout=None):
        return 0


def test_f2r3_whole_prompt_written_then_flush_error_is_uncertain(cell):
    fake = _FlushBreaksOnPrompt()
    ok, why = mesh._grok_leader_send(str(cell.grok_home), "DM body",
                                     _which=lambda n: cell.fake, _popen=fake,
                                     _start_ticks=cell.ticks, _admit=0.5)
    assert ok is None and "after the write started" in why
    prompt = fake.frames[-1]
    assert prompt["method"] == "session/prompt"
    assert prompt["params"]["prompt"][0]["text"].startswith("DM body\n\n[swarph delivery ")


def test_f2r3_sink_holds_it_owed_with_no_cursor_advance_or_resend(
        cell, monkeypatch, fake_state, capsys):
    import functools
    fake = _FlushBreaksOnPrompt()
    real = mesh._grok_leader_send
    monkeypatch.setattr(mesh, "_grok_leader_send", functools.partial(
        real, _which=lambda n: cell.fake, _popen=fake,
        _start_ticks=cell.ticks, _admit=0.5))
    from swarph_cli.commands import watchdog
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 1)
    sink = mesh.GrokLeaderSink(str(cell.grok_home))
    assert sink.deliver(fake_state, [_dm(11)], 11) is None
    led = fake_state.ledger(sink.name)
    assert led["last_delivered_id"] == 0 and led["wake_outstanding"] is True
    assert "UNCERTAIN" in capsys.readouterr().out
    assert sink.deliver(fake_state, [_dm(11)], 11) is None  # next poll: held
    assert fake.launched == 1  # no blind resend


# --- the sink -------------------------------------------------------------

@pytest.fixture()
def fake_state():
    ledgers = {}

    class FakeState:
        gateway = "http://gw:8788"
        self_name = "grok-researcher"
        token = "tok"

        def ledger(self, name):
            return ledgers.setdefault(name, {"last_delivered_id": 0,
                                             "last_delivery_at": 0.0,
                                             "consecutive_failures": 0})

    return FakeState()


def _dm(i, content="please look at card 2060"):
    return {"id": i, "from_node": "lab-ovh", "kind": "question",
            "content": content, "read_at": None}


def test_sink_sends_full_body_once_then_holds(monkeypatch, fake_state):
    calls = []
    monkeypatch.setattr(mesh, "_grok_leader_send",
                        lambda home, text: calls.append((home, text)) or (True, ""))
    sink = mesh.GrokLeaderSink("/h/.grok")
    assert sink.deliver(fake_state, [_dm(7, "full body here")], 7) is True
    assert calls[0][0] == "/h/.grok" and "full body here" in calls[0][1]
    assert fake_state.ledger(sink.name)["wake_outstanding"] is True


def test_sink_failure_is_named_and_not_delivered(monkeypatch, fake_state, capsys):
    monkeypatch.setattr(mesh, "_grok_leader_send",
                        lambda home, text: (False, "leader socket x missing"))
    sink = mesh.GrokLeaderSink("/h/.grok")
    assert sink.deliver(fake_state, [_dm(8)], 8) is False
    out = capsys.readouterr().out
    assert "grok-leader send FAILED: leader socket x missing" in out


def test_muse_sink_still_uses_module_muse_send(monkeypatch, fake_state):
    calls = []
    monkeypatch.setattr(mesh, "_muse_send",
                        lambda s, t: calls.append(s) or (True, ""))
    assert mesh.MuseSink("sess-m").deliver(fake_state, [_dm(9)], 9) is True
    assert calls == ["sess-m"]


def test_sink_uncertain_holds_owed_and_does_not_resend(monkeypatch, fake_state, capsys):
    calls = []
    monkeypatch.setattr(mesh, "_grok_leader_send",
                        lambda home, text: calls.append(text) or (None, "uncertain: x"))
    from swarph_cli.commands import watchdog
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 3)
    sink = mesh.GrokLeaderSink("/h/.grok")
    assert sink.deliver(fake_state, [_dm(10)], 10) is None  # owed, not delivered
    led = fake_state.ledger(sink.name)
    assert led["wake_outstanding"] is True and led["last_delivered_id"] == 0
    assert "grok-leader send UNCERTAIN: uncertain: x" in capsys.readouterr().out
    assert sink.deferred_reason.startswith("grok-leader send uncertain")
    # next poll, cell has not drained and the wake has not expired: no resend
    assert sink.deliver(fake_state, [_dm(10)], 10) is None
    assert len(calls) == 1


# --- validate #9466: V1 (the bound), V2/V3 (named outcomes), test gaps ----

import importlib.util as _ilu
from pathlib import Path as _P

_r1spec = _ilu.spec_from_file_location(
    "card1452_rework1_for_2060", _P(__file__).with_name("test_1452_rework1_engine.py"))
_r1 = _ilu.module_from_spec(_r1spec)
_r1spec.loader.exec_module(_r1)


def _uncertain_after(rig, monkeypatch, first_ok=True):
    """Real engine + real MuseSink (GrokLeaderSink inherits its deliver);
    the send records each attempt and returns UNCERTAIN after the first."""
    calls = {"n": 0}

    def send(_session, text):
        rig.sends.append((rig.clock["now"], text))
        calls["n"] += 1
        if calls["n"] == 1 and first_ok:
            return (True, "")
        return (None, "uncertain: no admission of the prompt within 15s")
    monkeypatch.setattr(mesh, "_muse_send", send)


def test_v1_uncertain_caught_up_refresh_counts_toward_the_bound(monkeypatch, tmp_path):
    rig = _r1._Rig(monkeypatch, tmp_path, "muse")
    _uncertain_after(rig, monkeypatch)
    rig.unread["n"] = 1
    rig.arrive(1)
    rig.poll(_r1.T0)                      # admitted; nothing owed after it
    rig.drive(_r1.T0 + 30, _r1.T0 + 86400)  # 24h, the cell never reads
    assert rig.send_times() == [0, 600, 1800, 4200], rig.send_times()
    assert len(rig.alert_calls) == 1
    assert int(round(rig.alert_calls[0][0] - _r1.T0)) == 7800


def test_v1_owed_path_stops_after_three_uncertain_sends_of_one_body(monkeypatch, tmp_path):
    rig = _r1._Rig(monkeypatch, tmp_path, "muse")
    _uncertain_after(rig, monkeypatch, first_ok=False)
    rig.unread["n"] = 1
    rig.arrive(1)
    rig.drive(_r1.T0, _r1.T0 + 86400)     # never admitted, never read
    assert rig.send_times() == [0, 600, 1800], rig.send_times()
    assert int(rig.led["last_delivered_id"]) == 0  # still owed, never advanced
    # a new DM is a new body: it may be sent once
    rig.arrive(2)
    rig.poll(_r1.T0 + 86430)
    assert len(rig.send_times()) == 4


def test_v1_drain_after_uncertain_moves_the_cursor_with_no_resend(monkeypatch, tmp_path):
    rig = _r1._Rig(monkeypatch, tmp_path, "muse")
    _uncertain_after(rig, monkeypatch, first_ok=False)
    rig.unread["n"] = 1
    rig.arrive(1)
    rig.poll(_r1.T0)
    rig.unread["n"] = 0                   # the cell read it: the proof
    rig.drive(_r1.T0 + 30, _r1.T0 + 7200)
    assert rig.send_times() == [0]
    assert int(rig.led["last_delivered_id"]) == 1


def test_v2_missing_session_cwd_is_named(cell):
    rows = json.loads((cell.grok_home / "active_sessions.json").read_text())
    rows[0]["cwd"] = str(cell.home / "gone")
    (cell.grok_home / "active_sessions.json").write_text(json.dumps(rows))
    ok, why = _send(cell)
    assert ok is False and "cwd" in why and "no longer exists" in why
    assert not cell.log.exists()  # nothing launched


def test_v3_unreadable_grok_home_is_named(cell, monkeypatch):
    def boom(self):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(mesh.Path, "exists", boom)
    ok, why = _send(cell)
    assert ok is False and "unreadable" in why


@_needs_shebang_client
def test_v3_any_exception_after_the_prompt_write_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "deep")
    ok, why = _send(cell)
    assert ok is None and "RecursionError" in why and "after the prompt write" in why


@_needs_shebang_client
def test_gap_running_text_alone_admits(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "running_only")
    assert _send(cell) == (True, "")


@_needs_shebang_client
def test_gap_cwd_is_passed_to_the_client(cell):
    assert _send(cell) == (True, "")
    start, _ = _requests(cell)
    assert os.path.realpath(start["cwd"]) == os.path.realpath(cell.cwd)


@pytest.mark.parametrize("mode", ["helper", "helper_ignores_term"])
@_needs_shebang_client
def test_gap_client_and_its_helper_are_reaped(cell, monkeypatch, mode):
    import subprocess as sp
    monkeypatch.setenv("FAKE_GROK_MODE", mode)
    procs = []

    def spy(*a, **k):
        p = sp.Popen(*a, **k)
        procs.append(p)
        return p
    assert mesh._grok_leader_send(str(cell.grok_home), "x", _which=lambda n: cell.fake,
                                  _popen=spy, _start_ticks=cell.ticks, _admit=1.0) == (True, "")
    assert procs and procs[0].returncode is not None  # the client was waited on
    helper = int((cell.home.parent / "helper.pid").read_text())
    for _ in range(50):
        try:
            os.kill(helper, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError(f"helper {helper} still running")


@_needs_shebang_client
def test_gap_post_prompt_error_with_non_int_code_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "prompt_error_strcode")
    ok, why = _send(cell)
    assert ok is None and "malformed error member" in why


def test_gap_expired_uncertain_refresh_marks_the_send_and_backs_off(monkeypatch, fake_state):
    monkeypatch.setattr(mesh, "_grok_leader_send", lambda home, text: (None, "uncertain: x"))
    from swarph_cli.commands import watchdog
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 2)
    sink = mesh.GrokLeaderSink("/h/.grok")
    led = fake_state.ledger(sink.name)
    led.update(wake_outstanding=True, last_wake_injected_at=1.0, wake_progress_at=1.0,
               wake_last_unread=2, wake_backoff_k=0, last_delivered_id=5)  # caught up
    assert sink.deliver(fake_state, [], 5) is None
    assert sink.uncertain_send is True and sink.refresh_send is True
    assert led["wake_backoff_k"] == 1  # the expiry backoff was taken



# --- V4c/V4d + #9483: the leader serving the TUI's own connection ---------

_needs_ss = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not __import__("shutil").which("ss"),
    reason="needs Linux /proc and ss")

_LEADER_CODE = r"""
import os, socket, sys, time
s = socket.socket(socket.AF_UNIX); s.bind(os.environ["SOCK"]); s.listen(4)
open(os.environ["READY"], "w").write("1")
conns = []
s.settimeout(0.2)
end = time.time() + 20
while time.time() < end:
    try:
        conns.append(s.accept()[0])
        if os.environ.get("INHERIT") == "1" and len(conns) == 1:
            import subprocess  # a child that inherits the TUI's connection
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                             pass_fds=(conns[0].fileno(),))
            open(os.environ["READY"] + ".child", "w").write("1")
    except socket.timeout:
        pass
"""

_TUI_CODE = r"""
import os, socket, sys, time
socks = []
if os.environ.get("CONNECT") in ("1", "2"):
    socks.append(socket.socket(socket.AF_UNIX)); socks[-1].connect(os.environ["SOCK"])
open(os.environ["READY"], "w").write("1")
if os.environ.get("CONNECT") == "2":  # later, connect again (to a second leader)
    while not os.path.exists(os.environ["GO2"]):
        time.sleep(0.02)
    socks.append(socket.socket(socket.AF_UNIX)); socks[-1].connect(os.environ["SOCK"])
    open(os.environ["READY"] + "2", "w").write("1")
time.sleep(20)
"""


def _wait(path):
    for _ in range(200):
        if os.path.exists(path):
            return
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


@pytest.fixture()
def topo(tmp_path):
    """Real processes: a stand-in leader serving <home>/leader.sock, and a
    stand-in TUI that connects (or not). The leader's cmdline reads
    `<dir>/grok-fake agent leader` (a symlink to python running ./agent)."""
    import shutil as sh
    import subprocess as sp
    import tempfile
    # AF_UNIX paths are capped near 108 bytes; pytest's tmp_path is longer.
    home = Path(tempfile.mkdtemp(prefix="g2060-", dir="/tmp"))
    procs = []

    def leader(grok_named=True, verb="agent", inherit=False):
        d = tmp_path / ("ld" + str(len(procs)))
        d.mkdir()
        (d / verb).write_text(_LEADER_CODE)  # python runs ./<verb>, argv stays as given
        exe = d / ("grok-fake" if grok_named else "other-fake")
        exe.symlink_to(sys.executable)
        ready = d / "ready"
        p = sp.Popen([str(exe), verb, "leader"], cwd=d,
                     env=dict(os.environ, SOCK=str(home / "leader.sock"), READY=str(ready),
                              INHERIT="1" if inherit else "0"))
        procs.append(p)
        p.ready = ready
        _wait(ready)
        return p

    def tui(connect=True):
        ready = tmp_path / f"tui{len(procs)}.ready"
        mode = "2" if connect == 2 else ("1" if connect else "0")
        p = sp.Popen([sys.executable, "-c", _TUI_CODE],
                     env=dict(os.environ, SOCK=str(home / "leader.sock"),
                              READY=str(ready), CONNECT=mode, GO2=str(tmp_path / "go2")))
        p.ready = ready
        procs.append(p)
        _wait(ready)
        time.sleep(0.3)  # let the leader accept
        return p

    yield home, leader, tui
    for p in procs:
        p.kill()
        p.wait()
    sh.rmtree(home, ignore_errors=True)


@_needs_ss
def test_v4d_tui_attached_to_a_grok_leader_gives_its_identity(topo):
    home, leader, tui = topo
    ld = leader()
    t = tui()
    ident, why = mesh._grok_tui_leader(home, t.pid)
    assert why == "" and ident == (ld.pid, mesh._proc_start_ticks(ld.pid))


@_needs_ss
def test_v4d_orphaned_leader_still_counts_when_the_tui_is_attached(topo):
    # V4d live: a restarted TUI joins the old leader, whose parent is NOT the
    # TUI. Here the leader is this test's child, not the TUI's, and it passes.
    home, leader, tui = topo
    ld = leader()
    t = tui()
    assert mesh._grok_tui_leader(home, t.pid)[0][0] == ld.pid


@_needs_ss
def test_v4c_tui_not_attached_is_refused(topo):
    home, leader, tui = topo
    leader()
    tui()                      # another client keeps the socket busy
    lone = tui(connect=False)  # the pinned TUI holds no connection
    ident, why = mesh._grok_tui_leader(home, lone.pid)
    assert ident is None and "not connected to the leader" in why


@_needs_ss
def test_v4c_nothing_connected_is_refused(topo):
    home, leader, tui = topo
    leader()
    lone = tui(connect=False)
    ident, why = mesh._grok_tui_leader(home, lone.pid)
    assert ident is None and "nothing is connected" in why


@_needs_ss
def test_9483_a_non_grok_server_is_refused_even_if_argv_says_leader(topo):
    home, leader, tui = topo
    leader(grok_named=False)   # cmdline: other-fake agent leader
    t = tui()
    ident, why = mesh._grok_tui_leader(home, t.pid)
    assert ident is None and "not `grok agent leader`" in why


@_needs_ss
def test_9483_grok_binary_without_the_agent_leader_argv_is_refused(topo):
    home, leader, tui = topo
    leader(verb="serve")       # cmdline: grok-fake serve leader
    t = tui()
    ident, why = mesh._grok_tui_leader(home, t.pid)
    assert ident is None and "not `grok agent leader`" in why


@_needs_ss
def test_9483_two_leaders_serving_the_tui_are_not_guessed(topo, tmp_path):
    home, leader, tui = topo
    leader()
    t = tui(connect=2)
    (home / "leader.sock").unlink()   # a second leader takes the path
    leader()
    (tmp_path / "go2").write_text("1")
    _wait(str(t.ready) + "2")
    time.sleep(0.3)
    ident, why = mesh._grok_tui_leader(home, t.pid)
    assert ident is None and "refusing to guess" in why


@_needs_proc
def test_9483_missing_ss_is_refused(tmp_path):
    ident, why = mesh._grok_tui_leader(tmp_path, os.getpid(), _which=lambda n: None)
    assert ident is None and "ss not found" in why


def test_v4c_send_refuses_before_launch_when_no_leader_serves_the_tui(cell, monkeypatch):
    seen = []
    monkeypatch.setattr(mesh, "_grok_tui_leader",
                        lambda home, pid: seen.append(pid) or (None, "a stray leader holds the socket"))
    ok, why = _send(cell)
    assert (ok, why) == (False, "a stray leader holds the socket")
    assert seen == [4242]          # checked against the PINNED TUI pid
    assert not cell.log.exists()   # nothing launched, so nothing spawned


@pytest.mark.parametrize("before,after", [
    ((201, 1), (202, 1)),   # a different leader, whatever its parent
    ((201, 1), (201, 2)),   # same pid, recycled: a different start time
    ((201, 1), None),       # no leader serves the TUI any more
])
@_needs_shebang_client
def test_9483_a_changed_leader_identity_is_uncertain(cell, monkeypatch, before, after):
    answers = iter([(before, ""), (after, "" if after else "nothing is connected")])
    monkeypatch.setattr(mesh, "_grok_tui_leader", lambda home, pid: next(answers))
    ok, why = _send(cell)
    assert ok is None and "leader changed during the send" in why


@_needs_shebang_client
def test_9483_the_same_leader_identity_is_delivered(cell, monkeypatch):
    answers = iter([((201, 1), ""), ((201, 1), "")])
    monkeypatch.setattr(mesh, "_grok_tui_leader", lambda home, pid: next(answers))
    assert _send(cell) == (True, "")


def test_9466_uncertain_send_flag_is_reset_at_the_next_deliver(monkeypatch, fake_state):
    outcomes = iter([(None, "uncertain: x")])
    monkeypatch.setattr(mesh, "_grok_leader_send", lambda home, text: next(outcomes))
    from swarph_cli.commands import watchdog
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 2)
    sink = mesh.GrokLeaderSink("/h/.grok")
    assert sink.deliver(fake_state, [_dm(12)], 12) is None and sink.uncertain_send is True
    assert sink.deliver(fake_state, [_dm(12)], 12) is None  # held: no send this poll
    assert sink.uncertain_send is False



# --- plan-review #9486: the client's OWN connection must reach the leader --

@_needs_ss
def test_9486_client_reaching_the_tuis_leader_is_bound(topo):
    home, leader, tui = topo
    a = leader()
    t = tui()
    ident, _ = mesh._grok_tui_leader(home, t.pid)
    client = tui()  # the injected client connects to the same path
    assert mesh._grok_client_bound(home, client.pid, ident) == (True, "")


@_needs_ss
def test_9486_rebound_path_sends_the_client_to_another_leader_refused(topo):
    home, leader, tui = topo
    a = leader()
    t = tui()                          # the TUI stays linked to A
    ident, _ = mesh._grok_tui_leader(home, t.pid)
    assert ident[0] == a.pid
    (home / "leader.sock").unlink()    # the pathname is rebound to B
    b = leader()
    client = tui()                     # a new client lands on B
    assert mesh._grok_tui_leader(home, t.pid)[0] == ident  # the TUI still sees A
    ok, why = mesh._grok_client_bound(home, client.pid, ident)
    assert ok is False and f"reaches [{b.pid}]" in why


@_needs_ss
def test_9486_client_without_a_connection_is_refused(topo):
    home, leader, tui = topo
    a = leader()
    t = tui()
    ident, _ = mesh._grok_tui_leader(home, t.pid)
    lone = tui(connect=False)
    ok, why = mesh._grok_client_bound(home, lone.pid, ident)
    assert ok is False and "holds no connection" in why


@_needs_shebang_client
def test_9486_send_stops_before_load_when_the_client_is_not_bound(cell, monkeypatch):
    seen = []
    monkeypatch.setattr(mesh, "_grok_client_bound",
                        lambda home, pid, leader: seen.append(leader) or (False, "reaches [9]"))
    ok, why = _send(cell)
    assert ok is False and why == "before session/load: reaches [9]"
    assert seen == [(777001, 5)]       # bound against the TUI's verified leader
    assert [r["method"] for r in _requests(cell)[1]] == ["initialize"]  # no load, no prompt


@_needs_ss
def test_9486_a_recycled_leader_identity_is_refused(topo):
    home, leader, tui = topo
    leader()
    t = tui()
    pid, ticks = mesh._grok_tui_leader(home, t.pid)[0]
    client = tui()
    ok, why = mesh._grok_client_bound(home, client.pid, (pid, ticks + 1))
    assert ok is False and "not the TUI's leader" in why


@_needs_ss
def test_9486_a_connection_held_by_a_child_in_the_clients_group_counts(topo, tmp_path):
    import subprocess as sp
    home, leader, tui = topo
    leader()
    t = tui()
    ident, _ = mesh._grok_tui_leader(home, t.pid)
    ready = tmp_path / "grp.ready"
    code = ("import os, subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', " + repr(_TUI_CODE) + "], "
            "env=dict(os.environ)); time.sleep(20)")
    parent = sp.Popen([sys.executable, "-c", code], start_new_session=True,
                      env=dict(os.environ, SOCK=str(home / "leader.sock"),
                               READY=str(ready), CONNECT="1"))
    try:
        _wait(str(ready))
        time.sleep(0.3)
        assert mesh._grok_client_bound(home, parent.pid, ident) == (True, "")
    finally:
        os.killpg(parent.pid, 9)
        parent.wait()



@_needs_ss
def test_security_a_process_name_that_is_not_utf8_does_not_break_the_checks(topo, tmp_path):
    # Any local user can name a process with bytes that are not UTF-8; the
    # group scan and the start-tick parse must not fail on it.
    import subprocess as sp
    home, leader, tui = topo
    leader()
    t = tui()
    ident, _ = mesh._grok_tui_leader(home, t.pid)
    evil = os.path.join(os.fsencode(str(tmp_path)), b"\xff\xfe(evil) x")
    os.symlink(b"/bin/sleep", evil)
    proc = sp.Popen([evil, "20"])
    try:
        time.sleep(0.2)
        assert b"\xff" in Path(f"/proc/{proc.pid}/stat").read_bytes()
        assert isinstance(mesh._proc_start_ticks(proc.pid), int)
        client = tui()
        assert mesh._grok_client_bound(home, client.pid, ident) == (True, "")
    finally:
        proc.kill()
        proc.wait()



# --- validate #9482 follow-ups F2-F4 ----------------------------------------

@_needs_ss
def test_f2_a_child_that_inherits_the_leaders_socket_does_not_block(topo):
    home, leader, tui = topo
    ld = leader(inherit=True)
    t = tui()
    _wait(str(ld.ready) + ".child")
    time.sleep(0.3)
    ident, why = mesh._grok_tui_leader(home, t.pid)
    assert why == "" and ident[0] == ld.pid   # the grok leader, not the child


@_needs_proc
def test_f3_an_ss_error_is_named(tmp_path):
    class R:
        returncode, stdout, stderr = 1, "", "Cannot open netlink socket"
    ident, why = mesh._grok_tui_leader(tmp_path, os.getpid(), _which=lambda n: "/bin/ss",
                                       _run=lambda *a, **k: R())
    assert ident is None and "ss failed (rc=1)" in why and "netlink" in why


@_needs_ss
def test_f4_a_grok_home_reached_through_a_symlink_still_matches(topo, tmp_path):
    home, leader, tui = topo
    ld = leader()
    t = tui()
    link = tmp_path / "linked-home"
    link.symlink_to(home)
    ident, why = mesh._grok_tui_leader(link, t.pid)
    assert why == "" and ident[0] == ld.pid
