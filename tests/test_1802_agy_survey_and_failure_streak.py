"""Card #1802 — 15-minute consecutive DELIVERY FAILED streak alert.

Covers:
  Monitor tracks consecutive DELIVERY FAILED timestamps per sink, sends ONE
  DM via escalation routing after 15 minutes naming the cell, sink, failure
  count, and first-failure time, sends no further DMs across polls or
  monitor restarts until a delivery succeeds, and resets cleanly on success.

Note: Antigravity feedback survey dismissal is handled via ``agy``'s
``showFeedbackSurvey=false`` setting rather than keystroke injection.
"""
from __future__ import annotations

from pathlib import Path

import swarph_cli.commands.mesh as mesh
from swarph_cli import escalation
from swarph_cli.gateway_default import GatewayNotConfigured


class _Engine:
    def __init__(
        self,
        tmp_path: Path,
        *,
        self_name: str = "gemini-researcher",
        observed_id: int = 5,
        gateway: str = "http://gw:8788",
        token: str = "tok",
    ):
        self.observed = {"last_msg_id": observed_id}
        self.min_interval_s = 0.0
        self.replay_limit = 50
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.inbox_log_path = tmp_path / "inbox.log"
        if not self.inbox_log_path.exists():
            self.inbox_log_path.write_text("", encoding="utf-8")
        self.log_prefix = "[monitor]"
        self.deliveries: dict = {}
        self.ledgers_path = tmp_path / "ledgers.json"
        self.ledgers = mesh._read_ledgers(self.ledgers_path)
        self.sinks: list = []
        self.gateway = gateway
        self.token = token
        self.self_name = self_name

    def ledger(self, name: str) -> dict:
        return self.ledgers.setdefault(name, mesh._new_ledger())


# ── 15-minute consecutive DELIVERY FAILED streak DM alert ───────────────────


class _FailingSink(mesh.Sink):
    is_push = True

    def __init__(self, target: str, *, outcomes: list | None = None, reason: str = "unrecognised TUI"):
        super().__init__(f"tmux:{target}")
        self.target = target
        self.outcomes = list(outcomes) if outcomes is not None else []
        self.default_reason = reason
        self.failure_reason = None
        self.refresh_send = False

    def deliver(self, state, dms, up_to_id):
        res = self.outcomes.pop(0) if self.outcomes else False
        self.failure_reason = self.default_reason if res is False else None
        return res


def _capture_posts(monkeypatch, statuses: list[int] | None = None, exc: Exception | None = None):
    posts: list[tuple[str, dict, str]] = []
    status_seq = list(statuses) if statuses is not None else []

    def fake_post(url: str, body: dict, token: str, **kw):
        posts.append((url, body, token))
        if exc is not None:
            raise exc
        code = status_seq.pop(0) if status_seq else 201
        return (code, {"id": len(posts)})

    monkeypatch.setattr(mesh, "_post_json", fake_post)
    return posts


def test_failure_streak_alerts_once_at_15m_persists_across_restart_and_resets(
    monkeypatch, tmp_path, lab_routing, capsys
):
    posts = _capture_posts(monkeypatch)
    clock = {"now": 1796000000.0}
    expected_iso = "2026-11-30T00:53:20Z"
    monkeypatch.setattr(mesh.time, "time", lambda: clock["now"])

    sink = _FailingSink("gemini-researcher:0.0")
    state = _Engine(tmp_path, self_name="gemini-researcher", observed_id=5)
    state.sinks = [sink]

    # Failures from t=0 up to t=840s (14m): zero DMs.
    for step in range(15):
        clock["now"] = 1796000000.0 + step * 60.0
        mesh._monitor_deliver(state)
    assert posts == []
    assert state.ledger(sink.name)["consecutive_failures"] == 15
    assert state.ledger(sink.name)["first_failure_at"] == 1796000000.0
    assert state.ledger(sink.name)["failure_alert_sent"] is False

    # Failure at t=900s (15m): sends ONE DM to lab-ovh naming all four items.
    clock["now"] = 1796000000.0 + 900.0
    mesh._monitor_deliver(state)
    assert len(posts) == 1
    url, body, token = posts[0]
    assert url == "http://gw:8788/messages"
    assert token == "tok"
    assert body["from_node"] == "gemini-researcher"
    assert body["to_node"] == "lab-ovh"
    assert body["kind"] == "fyi"
    assert "gemini-researcher" in body["content"]
    assert "tmux:gemini-researcher:0.0" in body["content"]
    assert "16" in body["content"]
    assert expected_iso in body["content"]
    assert state.ledger(sink.name)["failure_alert_sent"] is True

    # Continued failures at 16m, 20m, 60m and across a fresh MonitorState reload: NO MORE DMs.
    for extra in (960.0, 1200.0, 3600.0):
        clock["now"] = 1796000000.0 + extra
        mesh._monitor_deliver(state)
    assert len(posts) == 1

    reloaded = _Engine(tmp_path, self_name="gemini-researcher", observed_id=5)
    reloaded.sinks = [_FailingSink("gemini-researcher:0.0")]
    clock["now"] = 1796000000.0 + 4200.0
    mesh._monitor_deliver(reloaded)
    assert len(posts) == 1

    # Delivery succeeds -> streak & alert flag reset.
    reloaded.sinks = [_FailingSink("gemini-researcher:0.0", outcomes=[True])]
    clock["now"] = 1796000000.0 + 4500.0
    mesh._monitor_deliver(reloaded)
    led = reloaded.ledger(sink.name)
    assert led["consecutive_failures"] == 0
    assert led["first_failure_at"] is None
    assert led["failure_alert_sent"] is False
    assert led["last_delivered_id"] == 5

    # Subsequent 15m streak sends ONE fresh DM with the NEW first-failure time and count.
    reloaded.observed["last_msg_id"] = 6
    reloaded.sinks = [_FailingSink("gemini-researcher:0.0")]
    t2 = 1796000000.0 + 5000.0
    clock["now"] = t2
    mesh._monitor_deliver(reloaded)
    assert reloaded.ledger(sink.name)["consecutive_failures"] == 1
    assert reloaded.ledger(sink.name)["first_failure_at"] == t2
    assert len(posts) == 1

    clock["now"] = t2 + 900.0
    mesh._monitor_deliver(reloaded)
    assert len(posts) == 2
    assert "failures=2" in posts[1][1]["content"]
    assert expected_iso not in posts[1][1]["content"]
    assert state.ledger(sink.name) is not None
    capsys.readouterr()


def test_failure_streak_works_at_epoch_zero_clock(monkeypatch, tmp_path, lab_routing):
    posts = _capture_posts(monkeypatch)
    clock = {"now": 0.0}
    monkeypatch.setattr(mesh.time, "time", lambda: clock["now"])

    sink = _FailingSink("gemini-researcher:0.0")
    state = _Engine(tmp_path, self_name="gemini-researcher", observed_id=1)
    state.sinks = [sink]

    mesh._monitor_deliver(state)
    assert state.ledger(sink.name)["first_failure_at"] == 0.0
    assert posts == []

    clock["now"] = 900.0
    mesh._monitor_deliver(state)
    assert len(posts) == 1
    assert "1970-01-01T00:00:00Z" in posts[0][1]["content"]


def test_per_sink_independence_and_success_isolation(monkeypatch, tmp_path, lab_routing):
    posts = _capture_posts(monkeypatch)
    clock = {"now": 1000.0}
    monkeypatch.setattr(mesh.time, "time", lambda: clock["now"])

    sink_a = _FailingSink("cell-a:0.0")
    sink_b = _FailingSink("cell-b:0.0", outcomes=[False, True, True])
    state = _Engine(tmp_path, self_name="gemini-researcher", observed_id=3)
    state.sinks = [sink_a, sink_b]

    mesh._monitor_deliver(state)
    assert state.ledger(sink_a.name)["first_failure_at"] == 1000.0
    assert state.ledger(sink_b.name)["first_failure_at"] == 1000.0

    # sink_b succeeds while sink_a keeps failing beyond 15m -> alerts only for sink_a.
    clock["now"] = 1900.0
    mesh._monitor_deliver(state)
    assert len(posts) == 1
    assert "tmux:cell-a:0.0" in posts[0][1]["content"]
    assert "tmux:cell-b:0.0" not in posts[0][1]["content"]
    assert state.ledger(sink_a.name)["failure_alert_sent"] is True
    assert state.ledger(sink_b.name)["consecutive_failures"] == 0
    assert state.ledger(sink_b.name)["first_failure_at"] is None


def test_failed_dm_post_retries_on_next_poll_and_stops_after_200(
    monkeypatch, tmp_path, lab_routing, capsys
):
    posts = _capture_posts(monkeypatch, statuses=[503, 200])
    clock = {"now": 1000.0}
    monkeypatch.setattr(mesh.time, "time", lambda: clock["now"])

    sink = _FailingSink("gemini-researcher:0.0")
    state = _Engine(tmp_path, self_name="gemini-researcher", observed_id=2)
    state.sinks = [sink]

    mesh._monitor_deliver(state)
    clock["now"] = 1900.0
    mesh._monitor_deliver(state)  # 503 -> not marked sent
    assert len(posts) == 1
    assert state.ledger(sink.name)["failure_alert_sent"] is False

    clock["now"] = 1960.0
    mesh._monitor_deliver(state)  # 200 -> marked sent
    assert len(posts) == 2
    assert state.ledger(sink.name)["failure_alert_sent"] is True

    clock["now"] = 2020.0
    mesh._monitor_deliver(state)  # no third POST
    assert len(posts) == 2
    assert "status=503" in capsys.readouterr().err

    # Exception path (GatewayNotConfigured) also stays non-fatal and retries later.
    posts2 = _capture_posts(monkeypatch, exc=GatewayNotConfigured("no gw"))
    state2 = _Engine(tmp_path / "exc", self_name="gemini-researcher", observed_id=2)
    state2.sinks = [_FailingSink("gemini-researcher:0.0")]
    clock["now"] = 3000.0
    mesh._monitor_deliver(state2)
    clock["now"] = 3900.0
    mesh._monitor_deliver(state2)
    assert len(posts2) == 1
    assert state2.ledger("tmux:gemini-researcher:0.0")["failure_alert_sent"] is False


def test_standing_wake_refresh_failure_path_alerts_once_and_resets_on_success(
    monkeypatch, tmp_path, lab_routing
):
    import swarph_cli.commands.watchdog as watchdog

    posts = _capture_posts(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda gw, name, tok: 1)
    clock = {"now": 1600.0}
    monkeypatch.setattr(mesh.time, "time", lambda: clock["now"])

    sink = _FailingSink("gemini-researcher:0.0", outcomes=[False, False, True])
    state = _Engine(tmp_path, self_name="gemini-researcher", observed_id=5)
    state.sinks = [sink]
    led = state.ledger(sink.name)
    led["last_delivered_id"] = 5
    led["wake_outstanding"] = True
    led["last_wake_injected_at"] = 1000.0
    led["last_wake_progress_at"] = 1000.0

    # Refresh #1 fails at t=1600 -> sets first_failure_at=1600, backoff_k=1 (next expiry 1200s).
    mesh._monitor_deliver(state)
    assert led["consecutive_failures"] == 1
    assert led["first_failure_at"] == 1600.0
    assert posts == []

    # Refresh #2 fails at t=2800 (+1200s >= 900s) -> sends ONE alert.
    clock["now"] = 2800.0
    mesh._monitor_deliver(state)
    assert len(posts) == 1
    assert led["failure_alert_sent"] is True
    assert "failures=2" in posts[0][1]["content"]

    # Refresh #3 succeeds at t=5200 (+2400s) -> resets streak & alert flag.
    clock["now"] = 5200.0
    mesh._monitor_deliver(state)
    assert led["consecutive_failures"] == 0
    assert led["first_failure_at"] is None
    assert led["failure_alert_sent"] is False
    assert len(posts) == 1


def test_no_escalation_target_configured_prints_once_and_sends_nothing(
    monkeypatch, tmp_path, capsys
):
    posts = _capture_posts(monkeypatch)
    clock = {"now": 1000.0}
    monkeypatch.setattr(mesh.time, "time", lambda: clock["now"])
    assert escalation.target() is None

    sink = _FailingSink("gemini-researcher:0.0")
    state = _Engine(tmp_path, self_name="gemini-researcher", observed_id=1)
    state.sinks = [sink]

    mesh._monitor_deliver(state)
    clock["now"] = 1900.0
    mesh._monitor_deliver(state)
    clock["now"] = 1960.0
    mesh._monitor_deliver(state)

    assert posts == []
    assert state.ledger(sink.name)["failure_alert_sent"] is False
    err = capsys.readouterr().err
    assert err.count("no delivery-failure alert target configured") == 1


def test_self_target_routes_to_alternate_never_self_dms(
    monkeypatch, tmp_path, lab_routing
):
    posts = _capture_posts(monkeypatch)
    clock = {"now": 1000.0}
    monkeypatch.setattr(mesh.time, "time", lambda: clock["now"])

    sink = _FailingSink("lab-ovh:0.0")
    state = _Engine(tmp_path, self_name="lab-ovh", observed_id=1)
    state.sinks = [sink]

    mesh._monitor_deliver(state)
    clock["now"] = 1900.0
    mesh._monitor_deliver(state)

    assert len(posts) == 1
    assert posts[0][1]["from_node"] == "lab-ovh"
    assert posts[0][1]["to_node"] == "drop-on-meta-edge"
