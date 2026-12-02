"""Card #1914 (#7938): the codex no-progress stall alert is never held by,
and never DMs, the stalled cell.

A row held by the stalled cell makes the gateway write the ask's record DM
from the cell to itself. The cell's inbox view drops self-addressed DMs, so
that DM is never acked and pins the unread count the standing-wake hold
reads (#1915).

These run the REAL path: CodexSink in the real `_monitor_deliver` engine ->
stall_alert.send_stall_alert_routed -> _request -> _open_url, against a
stub gateway on 127.0.0.1 that records every request. Only the codex send,
the clock and the unread count are faked. HOME is a temp dir, so no
operator.json is read.
"""
import json
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import swarph_cli.commands.mesh as mesh
import swarph_cli.commands.watchdog as watchdog
from swarph_cli import escalation
from swarph_cli import stall_alert

T0 = 1_000_000.0
CELL = "cell-r1"
STALL = getattr(mesh, "CODEX_NEW_DM_STALL_S", 1800.0)


class _Gateway:
    def __init__(self):
        self.requests = []
        gw = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, body):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                gw.requests.append(("GET", self.path, None))
                self._reply({"obligations": []})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                gw.requests.append(("POST", self.path, json.loads(self.rfile.read(n) or b"{}")))
                self._reply({"id": 1})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def posts(self):
        return [(p, b) for m, p, b in self.requests if m == "POST"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in (escalation.ENV_TARGET, escalation.ENV_ALTERNATE):
        monkeypatch.delenv(name, raising=False)
    gw = _Gateway()
    yield gw
    gw.srv.shutdown()


def _run_stalled_codex_cell(monkeypatch, tmp_path, gw):
    """A never-draining codex cell with a DM every 120 s for STALL + 600 s."""
    clock = {"now": T0}
    monkeypatch.setattr(mesh, "time", types.SimpleNamespace(
        time=lambda: clock["now"], monotonic=lambda: clock["now"], sleep=lambda s: None))
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 10)
    monkeypatch.setattr(mesh, "_codex_send", lambda th, t: (True, ""))
    sink = mesh.CodexSink("thread-r1")
    state = mesh.MonitorState(self_name=CELL, state_dir=tmp_path, gateway=gw.url,
                              token="tok", sinks=[sink], poll_s=30, min_interval_s=0)
    next_id = 1
    for t in range(0, int(STALL) + 601, 30):
        clock["now"] = T0 + t
        if t % 120 == 0:
            mesh._log_dm(state, {"id": next_id, "from_node": "lab-ovh", "to_node": CELL,
                                 "kind": "question", "content": f"b{next_id}"})
            state.observed["last_msg_id"] = next_id
            next_id += 1
        mesh._monitor_deliver(state)
    return state.ledger(sink.name)


def _assert_nothing_held_by_or_sent_to_the_cell(gw):
    for path, body in gw.posts():
        assert body.get("holder") != CELL, f"row held by the stalled cell: {path} {body}"
        assert body.get("to_node") != CELL, f"DM addressed to the stalled cell: {path} {body}"


def test_no_alternate_routes_the_new_alert_to_the_escalation_target(monkeypatch, tmp_path, env):
    monkeypatch.setenv(escalation.ENV_TARGET, "lab-ovh")
    _run_stalled_codex_cell(monkeypatch, tmp_path, env)
    asks = [b for p, b in env.posts() if p == "/board/cards/989/ask"]
    assert len(asks) == 1, env.posts()
    assert asks[0]["holder"] == "lab-ovh" and asks[0]["created_by"] == CELL
    _assert_nothing_held_by_or_sent_to_the_cell(env)


def test_an_alternate_holds_the_new_alert(monkeypatch, tmp_path, env):
    monkeypatch.setenv(escalation.ENV_TARGET, "lab-ovh")
    monkeypatch.setenv(escalation.ENV_ALTERNATE, "alt-peer")
    _run_stalled_codex_cell(monkeypatch, tmp_path, env)
    asks = [b for p, b in env.posts() if p == "/board/cards/989/ask"]
    assert len(asks) == 1 and asks[0]["holder"] == "alt-peer"
    _assert_nothing_held_by_or_sent_to_the_cell(env)


def test_nothing_configured_skips_loudly_once_and_posts_nothing(monkeypatch, tmp_path, env, capsys):
    led = _run_stalled_codex_cell(monkeypatch, tmp_path, env)
    assert env.posts() == []
    err = capsys.readouterr().err
    assert err.count(f"stall alert for {CELL} SKIPPED") == 1
    assert int(led.get("standing_refresh_alerted_id") or 0) > 0, "skipped once, not every poll"


def test_the_cell_as_its_own_target_without_alternate_still_never_self_holds(monkeypatch, tmp_path, env, capsys):
    monkeypatch.setenv(escalation.ENV_TARGET, CELL)
    _run_stalled_codex_cell(monkeypatch, tmp_path, env)
    assert env.posts() == []
    assert "SKIPPED" in capsys.readouterr().err


def test_commander_copy_goes_to_the_commander_not_the_cell(monkeypatch, tmp_path, env):
    monkeypatch.setenv(escalation.ENV_TARGET, "lab-ovh")
    monkeypatch.setattr(stall_alert, "COMMANDER_COPY", True)
    _run_stalled_codex_cell(monkeypatch, tmp_path, env)
    dms = [b for p, b in env.posts() if p == "/messages"]
    assert len(dms) == 1 and dms[0]["to_node"] == "commander"
    _assert_nothing_held_by_or_sent_to_the_cell(env)


def test_the_pre_existing_tick_alert_is_unchanged(env):
    """send_stall_alert (the #989 tick alert) still holds its row by the
    stalled cell when no alternate is configured: card #1914 does not
    change it."""
    assert stall_alert.send_stall_alert(env.url, "tok", CELL, 60, 3) is True
    asks = [b for p, b in env.posts() if p == "/board/cards/989/ask"]
    assert len(asks) == 1 and asks[0]["holder"] == CELL
