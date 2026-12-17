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

from swarph_cli.commands import mesh
from swarph_cli.scripts import wake_watchdog

FAKE_LEADER = r'''
import json, os, sys, time
mode = os.environ.get("FAKE_GROK_MODE", "ok")
log = open(os.environ["FAKE_GROK_LOG"], "a")
log.write(json.dumps({"argv": sys.argv[1:], "home": os.environ.get("HOME"),
                      "cwd": os.getcwd()}) + "\n"); log.flush()
def out(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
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
    monkeypatch.setattr(mesh, "_grok_tui_leader", lambda home, pid: (True, ""))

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


def test_proc_start_ticks_reads_own_process():
    raw = open(f"/proc/{os.getpid()}/stat").read()
    want = int(raw.rsplit(")", 1)[1].split()[19])
    assert mesh._proc_start_ticks(os.getpid()) == want
    assert mesh._proc_start_ticks(2 ** 31 - 2) is None


# --- the send -------------------------------------------------------------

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


def test_load_error_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "load_error")
    ok, why = _send(cell)
    assert not ok and "session/load sess-live refused" in why
    assert "Session not found" in why
    assert [r["method"] for r in _requests(cell)[1]] == ["initialize", "session/load"]


def test_prompt_refusal_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "prompt_error")
    ok, why = _send(cell)
    assert not ok and "session/prompt refused" in why and "busy" in why


def test_hang_times_out_within_bound(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "hang")
    t0 = time.monotonic()
    ok, why = _send(cell, _timeout=1.5)
    assert not ok and "initialize timed out" in why
    assert time.monotonic() - t0 < 1.5 + 6  # timeout plus the terminate wait


def test_client_exit_named(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "exit_after_init")
    ok, why = _send(cell)
    assert not ok and "initialize: leader client exited" in why


def test_agent_permission_request_is_cancelled_and_flow_continues(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "perm")
    assert _send(cell) == (True, "")
    rows = [json.loads(l) for l in cell.log.read_text().splitlines()[1:]]
    answer = [r for r in rows if r.get("id") == 99 and "method" not in r]
    assert answer and answer[0]["result"] == {"outcome": {"outcome": "cancelled"}}


# --- plan-review #9467: admission proof, bounded writes, frame validation --

def test_f1_exit_after_prompt_is_uncertain_not_delivered(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "exit_after_prompt")
    ok, why = _send(cell)
    assert ok is None and why.startswith("uncertain:")
    assert "exited" in why and "rc=23" in why


def test_f1_no_admission_in_window_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "silent")
    t0 = time.monotonic()
    ok, why = _send(cell, _admit=0.5)
    assert ok is None and "no admission of the prompt" in why
    assert time.monotonic() - t0 < 0.5 + 6


def test_f1_foreign_session_frame_does_not_count_as_admission(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "foreign_only")
    ok, why = _send(cell, _admit=0.5)
    assert ok is None and "no admission of the prompt" in why


def test_f1_user_message_echo_counts_as_admission(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "echo")
    assert _send(cell, "x" * 120) == (True, "")


def test_f2_blocked_prompt_write_is_bounded_and_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "noread")
    t0 = time.monotonic()
    ok, why = _send(cell, "y" * 2_000_000, _timeout=1.5)
    took = time.monotonic() - t0
    assert ok is None and "write timed out" in why
    assert took < 1.5 + 6  # deadline plus the kill-and-reap


def test_f3_non_object_frame_is_a_named_protocol_error(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "nonobject")
    ok, why = _send(cell)
    assert ok is False and "initialize: protocol error: non-object frame list" in why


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


def test_f1r2_other_prompts_header_chunk_is_not_admission(cell, monkeypatch):
    a, b = _two_muse_prompts()
    monkeypatch.setenv("FAKE_GROK_MODE", "chunk_env")
    monkeypatch.setenv("FAKE_GROK_CHUNK", b[:45])
    ok, why = _send(cell, a)
    assert ok is None and why.startswith("uncertain:")


def test_f1r2_stale_queue_entry_of_an_earlier_attempt_is_not_admission(cell, monkeypatch):
    a, _ = _two_muse_prompts()
    monkeypatch.setenv("FAKE_GROK_MODE", "queue_env")
    monkeypatch.setenv("FAKE_GROK_QTEXT", a + "\n\n[swarph delivery 0000000000000000]")
    ok, why = _send(cell, a, _admit=0.5)
    assert ok is None and "no admission of the prompt" in why


def test_f1r2_each_attempt_gets_its_own_nonce(cell):
    assert _send(cell, "same body") == (True, "")
    assert _send(cell, "same body") == (True, "")
    prompts = [r["params"]["prompt"][0]["text"]
               for r in (json.loads(l) for l in cell.log.read_text().splitlines())
               if r.get("method") == "session/prompt"]
    assert len(prompts) == 2 and prompts[0] != prompts[1]


def test_f3r2_matching_id_with_neither_result_nor_error_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "bare_response")
    ok, why = _send(cell)
    assert ok is None and "neither or both result and error" in why


def test_f3r2_malformed_error_after_prompt_is_uncertain_not_refusal(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "prompt_error_array")
    ok, why = _send(cell)
    assert ok is None and "malformed error member" in why


def test_f3r2_non_object_prompt_result_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "result_null")
    ok, why = _send(cell)
    assert ok is None and "not an object" in why


def test_f3r2_bool_id_does_not_match_request_one(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "bool_id")
    ok, why = _send(cell, _timeout=1.0)
    assert ok is False and "initialize timed out" in why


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


def test_v3_any_exception_after_the_prompt_write_is_uncertain(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "deep")
    ok, why = _send(cell)
    assert ok is None and "RecursionError" in why and "after the prompt write" in why


def test_gap_running_text_alone_admits(cell, monkeypatch):
    monkeypatch.setenv("FAKE_GROK_MODE", "running_only")
    assert _send(cell) == (True, "")


def test_gap_cwd_is_passed_to_the_client(cell):
    assert _send(cell) == (True, "")
    start, _ = _requests(cell)
    assert os.path.realpath(start["cwd"]) == os.path.realpath(cell.cwd)


@pytest.mark.parametrize("mode", ["helper", "helper_ignores_term"])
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



# --- validate #9466 V4c: only the TUI's own leader may take the prompt ----

def _spawn(argv):
    import subprocess as sp
    return sp.Popen(argv)


def _lock(tmp_path, pid):
    (tmp_path / "leader.lock").write_text(f"{pid}\n")
    return tmp_path


def test_v4c_tui_child_leader_passes(tmp_path):
    child = _spawn([sys.executable, "-c", "import time; time.sleep(10)", "agent", "leader"])
    try:
        assert mesh._grok_tui_leader(_lock(tmp_path, child.pid), os.getpid()) == (True, "")
    finally:
        child.kill(); child.wait()


def test_v4c_stray_leader_not_the_tuis_child_is_refused(tmp_path):
    child = _spawn([sys.executable, "-c", "import time; time.sleep(10)", "agent", "leader"])
    try:
        ok, why = mesh._grok_tui_leader(_lock(tmp_path, child.pid), 1)  # TUI is not its parent
        assert ok is False and "stray leader" in why
    finally:
        child.kill(); child.wait()


def test_v4c_dead_or_missing_or_foreign_leader_is_refused(tmp_path):
    ok, why = mesh._grok_tui_leader(tmp_path, os.getpid())
    assert ok is False and "no leader recorded" in why
    ok, why = mesh._grok_tui_leader(_lock(tmp_path, 2 ** 31 - 2), os.getpid())
    assert ok is False and "is not running" in why
    child = _spawn(["sleep", "10"])
    try:
        ok, why = mesh._grok_tui_leader(_lock(tmp_path, child.pid), os.getpid())
        assert ok is False and "not a grok leader" in why
    finally:
        child.kill(); child.wait()


def test_v4c_send_refuses_before_launch_when_the_leader_is_not_the_tuis(cell, monkeypatch):
    seen = []
    monkeypatch.setattr(mesh, "_grok_tui_leader",
                        lambda home, pid: seen.append(pid) or (False, "a stray leader holds the socket"))
    ok, why = _send(cell)
    assert (ok, why) == (False, "a stray leader holds the socket")
    assert seen == [4242]          # checked against the PINNED TUI pid
    assert not cell.log.exists()   # nothing launched, so nothing spawned


def test_v4c_leader_changed_during_the_send_is_uncertain(cell, monkeypatch):
    answers = iter([(True, ""), (False, "leader pid 9 is not the TUI's")])
    monkeypatch.setattr(mesh, "_grok_tui_leader", lambda home, pid: next(answers))
    ok, why = _send(cell)
    assert ok is None and "leader changed during the send" in why
