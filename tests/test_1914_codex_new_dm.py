"""Card #1914: during a standing wake the codex sink sends NEW DM bodies,
at most one `codex queue` message per CODEX_NEW_DM_MIN_INTERVAL_S (120 s).
Refresh-only polls keep the #1452 hold; tmux and muse sinks are unchanged.

Driven through the REAL `_monitor_deliver` engine with real sinks; only the
send functions, the clock (`mesh.time`) and the gateway unread count are
faked, as in test_1452_rework1_engine.py.
"""
import types

import pytest

import swarph_cli.commands.mesh as mesh
import swarph_cli.commands.watchdog as watchdog
from swarph_cli import stall_alert as alerts

T0 = 1_000_000.0
RATE = getattr(mesh, "CODEX_NEW_DM_MIN_INTERVAL_S", 120.0)
STALL = getattr(mesh, "CODEX_NEW_DM_STALL_S", 1800.0)


def _dm(i):
    return {"id": i, "from_node": "lab-ovh", "to_node": "cell-r1", "kind": "question",
            "content": f"body-{i}", "read_at": None}


class _Rig:
    def __init__(self, monkeypatch, tmp_path, kind="codex"):
        self.clock = {"now": T0}
        self.sends = []
        self.unread = {"n": 5}
        self.unread_calls = []
        self.alerts = []
        self.clears = []
        self.send_ok = {"v": (True, "")}
        monkeypatch.setattr(mesh, "time", types.SimpleNamespace(
            time=lambda: self.clock["now"], monotonic=lambda: self.clock["now"],
            sleep=lambda s: None))

        def unread(*a, **k):
            self.unread_calls.append(self.clock["now"])
            return self.unread["n"]
        monkeypatch.setattr(watchdog, "_gateway_unread_count", unread)
        monkeypatch.setattr(alerts, "send_stall_alert",
                            lambda *a: self.alerts.append((self.clock["now"], a)) or True)
        monkeypatch.setattr(alerts, "send_stall_alert_routed",
                            lambda *a: self.alerts.append((self.clock["now"], a)) or True)
        monkeypatch.setattr(alerts, "clear_stall_alert",
                            lambda *a: self.clears.append(self.clock["now"]) or True)
        if kind == "codex":
            def send(th, text):
                if self.send_ok["v"][0]:
                    self.sends.append((self.clock["now"], text))
                return self.send_ok["v"]
            monkeypatch.setattr(mesh, "_codex_send", send)
            sink = mesh.CodexSink("thread-1914")
        elif kind == "muse":
            monkeypatch.setattr(mesh, "_muse_send",
                                lambda s, t: self.sends.append((self.clock["now"], t)) or (True, ""))
            sink = mesh.MuseSink("sess-1914")
        else:
            monkeypatch.setattr(mesh, "_tmux_wake",
                                lambda t: self.sends.append((self.clock["now"], None)) or True)
            monkeypatch.setattr(mesh, "_tmux_enter", lambda t: True)
            monkeypatch.setattr(mesh, "_capture_pane_lines", lambda t: ["row"])
            monkeypatch.setattr(mesh, "_composer_state", lambda t: "clear")
            monkeypatch.setattr(mesh, "_tmux_session_created", lambda t: T0 - 7200)
            monkeypatch.setattr(mesh, "_agent_running", lambda t: False)
            monkeypatch.setattr(mesh, "_pane_in_mode", lambda t: False)
            monkeypatch.setattr(mesh, "_opencode_in_progress", lambda *a, **k: None)
            monkeypatch.setattr(mesh, "_grok_in_progress", lambda t: False)
            monkeypatch.setattr(mesh, "_opencode_turn_finished_target", lambda t: False)
            monkeypatch.setattr(mesh, "_grok_turn_finished_target", lambda t: False)
            sink = mesh.TmuxSink("cell-r1:0.0")
        self.sink = sink
        self.state = mesh.MonitorState(
            self_name="cell-r1", state_dir=tmp_path, gateway="http://gw:8788",
            token="tok", sinks=[sink], poll_s=30, min_interval_s=0)

    @property
    def led(self):
        return self.state.ledger(self.sink.name)

    def arrive(self, i):
        mesh._log_dm(self.state, _dm(i))
        self.state.observed["last_msg_id"] = i

    def poll(self, t):
        self.clock["now"] = T0 + t
        mesh._monitor_deliver(self.state)

    def times(self):
        return [int(round(t - T0)) for t, _ in self.sends]


def test_held_codex_sink_sends_a_new_dm_within_the_rate_window(monkeypatch, tmp_path, capsys):
    rig = _Rig(monkeypatch, tmp_path)
    rig.arrive(1)
    rig.poll(0)                                   # fresh wake
    assert rig.times() == [0] and rig.led["wake_outstanding"]
    rig.arrive(2)
    for t in (30, 60, 90):
        rig.poll(t)                               # inside the rate window: held owed
    assert rig.times() == [0]
    assert rig.led["last_delivered_id"] == 1
    assert "new DM held owed by the 120s send rate limit" in capsys.readouterr().out
    rig.poll(120)                                 # rate window over: the new body goes
    assert rig.times() == [0, 120]
    assert "body-2" in rig.sends[1][1] and "body-1" not in rig.sends[1][1]
    assert rig.led["last_delivered_id"] == 2


def test_refresh_only_polls_keep_the_hold(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.arrive(1)
    rig.poll(0)
    for t in range(30, 600, 30):                  # nothing new owed, unread flat
        rig.poll(t)
    assert rig.times() == [0], "no refresh before the #1452 expiry"
    rig.poll(600)
    assert rig.times() == [0, 600]
    assert "body-1" not in rig.sends[1][1] and "unread" in rig.sends[1][1]


def test_hold_reads_the_live_unread_count_every_poll(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.arrive(1)
    rig.poll(0)
    rig.led["wake_last_unread"] = 99              # a stale cached figure
    rig.unread_calls.clear()
    for t in (30, 60):
        rig.poll(t)
    assert [int(c - T0) for c in rig.unread_calls].count(30) >= 1
    assert [int(c - T0) for c in rig.unread_calls].count(60) >= 1


def test_stale_cached_unread_cannot_extend_the_hold(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.arrive(1)
    rig.poll(0)
    rig.led["wake_last_unread"] = 99              # cache says much unread
    rig.unread["n"] = 0                           # the gateway says drained
    rig.poll(30)
    assert not rig.led["wake_outstanding"], "the live 0 ends the hold; the cache cannot"
    rig.unread["n"] = 1
    rig.arrive(2)
    rig.poll(60)                                  # inside the 120 s rate window
    assert rig.times() == [0, 60], "no standing hold left: the next DM goes at once"
    assert "body-2" in rig.sends[1][1]


def test_long_turn_does_not_pile_up_queue_messages(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.unread["n"] = 40                          # a long turn: nothing drains
    next_id = 1
    for t in range(0, 3601, 30):                  # a new DM on EVERY poll for an hour
        rig.arrive(next_id)
        next_id += 1
        rig.poll(t)
    times = rig.times()
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert min(gaps) >= RATE, f"two queue messages closer than the rate: {gaps}"
    assert len(times) <= 3600 // RATE + 1
    sent_ids = [int(line.split("id=")[1].split()[0])
                for _, text in rig.sends for line in text.splitlines()
                if line.startswith("--- id=")]
    owed = list(range(1, next_id))
    delivered = [i for i in owed if i <= rig.led["last_delivered_id"]]
    assert sorted(sent_ids) == delivered, "every delivered body sent exactly once"
    assert owed[-1] - rig.led["last_delivered_id"] < RATE // 30 + 1


@pytest.mark.parametrize("kind", ["muse", "tmux"])
def test_tmux_and_muse_sinks_still_hold_new_dms(monkeypatch, tmp_path, kind):
    rig = _Rig(monkeypatch, tmp_path, kind)
    rig.arrive(1)
    rig.poll(0)
    rig.arrive(2)
    for t in range(30, 600, 30):
        rig.poll(t)
    assert rig.times() == [0], f"{kind}: unchanged #1452 hold, no send before 600 s"


def test_never_draining_cell_still_raises_the_stall_alert_once(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.unread["n"] = 10
    next_id = 1
    for t in range(0, 3601, 30):
        if t % 120 == 0:
            rig.arrive(next_id)
            next_id += 1
        rig.poll(t)
    assert len(rig.alerts) == 1
    assert rig.alerts[0][0] - T0 <= STALL + RATE
    assert rig.clears == []
    rig.unread["n"] = 0                           # the cell finally drains
    rig.poll(3630)
    assert rig.clears and rig.led["standing_refresh_alerted_id"] == 0


def test_a_failed_new_dm_send_is_loud_and_keeps_the_dm_owed(monkeypatch, tmp_path, capsys):
    rig = _Rig(monkeypatch, tmp_path)
    rig.arrive(1)
    rig.poll(0)
    rig.arrive(2)
    rig.send_ok["v"] = (False, "codex queue exited 1: no such thread")
    rig.poll(120)
    out = capsys.readouterr().out
    assert "codex send FAILED: codex queue exited 1" in out
    assert rig.led["last_delivered_id"] == 1
    assert rig.led.get("consecutive_failures") == 1, "counted as a failure, not a deferral"


def test_unreadable_gateway_does_not_block_a_new_dm_at_the_rate(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.arrive(1)
    rig.poll(0)
    rig.unread["n"] = None
    rig.arrive(2)
    rig.poll(60)
    assert rig.times() == [0]
    rig.poll(120)
    assert rig.times() == [0, 120] and "body-2" in rig.sends[1][1]


def test_new_dm_sends_never_reset_the_stall_count_or_clear_the_alert(monkeypatch, tmp_path):
    """A message on every poll: three polls in four are held by the rate.
    The new-DM sends are not drain evidence, so the held-poll count keeps
    climbing and nothing clears a stall alert while the cell never drains."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.unread["n"] = 40
    ticks = []
    next_id = 1
    for t in range(0, 3601, 30):
        rig.arrive(next_id)
        next_id += 1
        rig.poll(t)
        ticks.append(int(rig.led.get("deferred_ticks", 0) or 0))
    assert rig.clears == [], "no send may clear the stall alert of a never-draining cell"
    assert ticks == sorted(ticks), f"held-poll count was reset by a send: {ticks}"
    assert ticks[-1] >= 80
