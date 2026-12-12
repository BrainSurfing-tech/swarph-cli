"""Card #2028 body_version 6. One test per invariant and listed fixture."""
import json

from swarph_cli.commands import mesh, monitor
from swarph_cli.commands import watchdog

from test_2028_codex_pin_ledger import (
    N, OTHER, SESSION, _dm, _env, _pin, _run, _state,
)

V = "33333333-3333-4333-8333-333333333333"
LIVE = "01a2415d-1111-4111-8111-111111111111"


def _bodies(sent):
    return [text for _thread, text in sent if "--- id=" in text]


def _patch_send(monkeypatch):
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send",
        lambda thread, text: sent.append((thread, text)) or (True, ""),
    )
    return sent


def test_i6_r0_refuses_two_codex_sinks_without_a_write(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=51,
        ledgers={f"codex:{SESSION}": {"last_delivered_id": 50}},
        dms=(51,),
    )
    before = (state / "ledgers.json").read_bytes()

    rc = _run(state, "--deliver", "codex:@pin", "--deliver", f"codex:{SESSION}")

    assert rc == 2 and sent == []
    assert (state / "ledgers.json").read_bytes() == before
    assert not (state / "monitor.pid").exists()


def test_f2_distinct_sessions_also_refuse_on_r0(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    state = _state(tmp_path, cursor=1, ledgers={}, dms=(1,))
    before = (state / "ledgers.json").read_bytes()

    rc = _run(state, "--deliver", "codex:@pin", "--deliver", f"codex:{OTHER}")

    assert rc == 2 and sent == []
    assert (state / "ledgers.json").read_bytes() == before


def test_i5_pull_is_not_a_cursor(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=N + 1,
        ledgers={
            "codex:@pin": {"last_delivered_id": N, "bound_session": SESSION},
            "pull": {"last_delivered_id": 999},
        },
        dms=(N + 1,),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert _bodies(sent) and f"--- id={N + 1} " in _bodies(sent)[0]
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["pull"] == {"last_delivered_id": 999}


def test_i9047_high_alias_continues_above_its_own_cursor(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=101,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 52},
            "codex:@pin": {"last_delivered_id": 100, "bound_session": OTHER},
        },
        dms=(100, 101),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    text = _bodies(sent)[0]
    assert "--- id=101 " in text and "--- id=100 " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == 101
    assert ledgers["codex:@pin"]["bound_session"] == SESSION
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 52


def test_i9047_unbound_high_alias_also_continues_at_101(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=101,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 52},
            "codex:@pin": {"last_delivered_id": 100},
        },
        dms=(100, 101),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    text = _bodies(sent)[0]
    assert "--- id=101 " in text and "--- id=100 " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == 101


def test_i7_bind_arms_one_summary_when_unread_is_positive(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 1)
    state = _state(
        tmp_path, cursor=50,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 50},
            "codex:@pin": {"last_delivered_id": 50},
        },
        dms=(50,),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    summaries = [text for _thread, text in sent if text.startswith("You have ")]
    assert summaries == [
        "You have 1 unread mesh DM(s). "
        "Read each and act per your standing instructions."
    ]
    assert _bodies(sent) == []
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == 50


def test_i7_unread_zero_sends_nothing(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 0)
    state = _state(
        tmp_path, cursor=50,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 50},
            "codex:@pin": {"last_delivered_id": 50},
        },
        dms=(50,),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert sent == []


def test_i1b_drain_to_zero_does_not_lower_the_cursor(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 0)
    state = _state(
        tmp_path, cursor=53,
        ledgers={
            "codex:@pin": {
                "last_delivered_id": 100,
                "bound_session": SESSION,
                "wake_outstanding": True,
            },
        },
        dms=(51, 52, 53),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert _bodies(sent) == []
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == 100


def test_i10_unread_check_stops_after_three_attempts(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: None)
    state = _state(
        tmp_path, cursor=50,
        ledgers={"codex:@pin": {"last_delivered_id": 50, "bound_session": SESSION}},
        dms=(50,),
    )
    before = json.loads((state / "ledgers.json").read_text())
    running = mesh.MonitorState(
        self_name="sec-daybreak", state_dir=state, gateway="http://127.0.0.1:9",
        token="tok", sinks=[mesh.CodexSink("@pin")], poll_s=30, min_interval_s=0,
    )
    running.codex_unread_arm = True

    for _ in range(3):
        mesh._codex_unread_check(running)

    err = capsys.readouterr().err
    assert err.count("stopped after 3 attempts") == 1
    assert json.loads((state / "ledgers.json").read_text()) == before
    assert running.ledgers["codex:@pin"]["last_delivered_id"] == 50


def test_i8_and_f4_recovery_uses_the_archive_tail_and_no_bodies(
    tmp_path, monkeypatch
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 1)
    state = _state(
        tmp_path, cursor=9,
        ledgers={"codex:@pin": {"last_delivered_id": "nope"}},
        dms=(4, 9),
    )

    assert _run(state, "--deliver", "codex:@pin", "--recover-codex-pin") == 0

    assert _bodies(sent) == []
    assert any(text.startswith("You have 1 unread") for _thread, text in sent)
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == 9
    assert ledgers["codex:@pin"]["bound_session"] == SESSION


def test_i2_recovery_refuses_without_an_archive_boundary(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    cases = (None, "", "not-json\n")
    for inbox in cases:
        state = tmp_path / f"state-{inbox is None}-{len(inbox or '')}"
        state.mkdir()
        (state / "cursor.json").write_text(json.dumps({"last_msg_id": 3}))
        (state / "ledgers.json").write_text(json.dumps({
            "codex:@pin": {"last_delivered_id": "nope"},
        }))
        if inbox is not None:
            (state / "inbox.log").write_text(inbox)
        before = (state / "ledgers.json").read_bytes()

        rc = _run(state, "--deliver", "codex:@pin", "--recover-codex-pin")

        err = capsys.readouterr().err
        assert rc == 2 and sent == []
        assert "no trusted no-replay boundary" in err
        assert (state / "ledgers.json").read_bytes() == before


def test_i9_explicit_rollback_floors_at_the_alias_cursor(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=53,
        ledgers={
            "codex:@pin": {"last_delivered_id": 53, "bound_session": SESSION},
            f"codex:{SESSION}": {"last_delivered_id": 50},
        },
        dms=(51, 52, 53),
    )
    alias = json.loads((state / "ledgers.json").read_text())["codex:@pin"]

    assert _run(state, "--deliver", f"codex:{SESSION}") == 0

    assert _bodies(sent) == []
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 53
    assert ledgers["codex:@pin"] == alias


def test_i9054_explicit_recovery_leaves_the_alias_untouched(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=50,
        ledgers={
            "codex:@pin": {"last_delivered_id": "nope"},
            f"codex:{SESSION}": {"last_delivered_id": 50},
        },
        dms=(50,),
    )
    before = (state / "ledgers.json").read_bytes()
    alias = json.loads(before)["codex:@pin"]

    rc = _run(state, "--deliver", f"codex:{SESSION}")
    assert rc == 2 and sent == []
    assert "codex:@pin" in capsys.readouterr().err
    assert (state / "ledgers.json").read_bytes() == before

    assert _run(state, "--deliver", f"codex:{SESSION}", "--recover-codex-pin") == 0
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 50
    assert ledgers["codex:@pin"] == alias
    assert _bodies(sent) == []


def test_i9054_explicit_recovery_without_a_floor_uses_the_archive(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 0)
    state = _state(
        tmp_path, cursor=9,
        ledgers={
            "codex:@pin": {"last_delivered_id": "nope"},
            f"codex:{SESSION}": {"last_delivered_id": "nope"},
        },
        dms=(4, 9),
    )
    alias = json.loads((state / "ledgers.json").read_text())["codex:@pin"]

    assert _run(state, "--deliver", f"codex:{SESSION}", "--recover-codex-pin") == 0

    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 9
    assert ledgers["codex:@pin"] == alias
    assert _bodies(sent) == []


def test_i3_and_i11_recovery_leaves_a_corrupt_inactive_ledger(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 0)
    state = _state(
        tmp_path, cursor=10,
        ledgers={
            "codex:@pin": {"last_delivered_id": 10, "bound_session": SESSION},
            f"codex:{V}": {"last_delivered_id": "nope"},
        },
        dms=(10,),
    )
    corrupt = json.loads((state / "ledgers.json").read_text())[f"codex:{V}"]

    assert _run(state, "--deliver", "codex:@pin", "--recover-codex-pin") == 0
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers[f"codex:{V}"] == corrupt
    assert ledgers["codex:@pin"]["last_delivered_id"] == 10
    assert _bodies(sent) == []

    frozen = (state / "ledgers.json").read_bytes()
    (state / "monitor.pid").unlink(missing_ok=True)
    rc = _run(state, "--deliver", "codex:@pin")
    err = capsys.readouterr().err
    assert rc == 2
    assert f"codex:{V}" in err
    assert (state / "ledgers.json").read_bytes() == frozen


def test_sec_daybreak_live_shape_does_not_replay(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, LIVE)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=122201,
        ledgers={
            f"codex:{LIVE}": {"last_delivered_id": 122200},
            "codex:@pin": {"last_delivered_id": 0},
        },
        dms=(122199, 122200, 122201),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    text = _bodies(sent)[0]
    assert "--- id=122201 " in text
    assert "--- id=122199 " not in text and "--- id=122200 " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == 122201
    assert ledgers["codex:@pin"]["bound_session"] == LIVE
    assert ledgers[f"codex:{LIVE}"]["last_delivered_id"] == 122200


def test_i4_pin_change_mid_run_does_not_replay(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    state = _state(
        tmp_path, cursor=40,
        ledgers={"codex:@pin": {"last_delivered_id": 40, "bound_session": SESSION}},
        dms=(40,),
    )
    running = mesh.MonitorState(
        self_name="sec-daybreak", state_dir=state, gateway="http://127.0.0.1:9",
        token="tok", sinks=[mesh.CodexSink("@pin")], poll_s=30, min_interval_s=0,
    )
    pin = tmp_path / "xdg" / "swarph" / "sessions" / "sec-daybreak.codex-pin"
    pin.write_text(OTHER + "\n")

    mesh._codex_before_deliver(running)

    err = capsys.readouterr().err
    assert f"{SESSION} -> {OTHER}" in err
    assert running.ledgers["codex:@pin"]["bound_session"] == OTHER
    assert running.ledgers["codex:@pin"]["last_delivered_id"] == 40
    assert running.codex_unread_arm is True


def test_i4_pin_removed_mid_run_does_not_advance(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    path = _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    alerts = []
    monkeypatch.setattr(mesh, "_DELIVERY_FAILURE_ALERT_S", 0)
    monkeypatch.setattr(
        mesh, "_send_delivery_failure_alert",
        lambda *a, **k: alerts.append(1) or True,
    )
    state = _state(
        tmp_path, cursor=41,
        ledgers={"codex:@pin": {"last_delivered_id": 40, "bound_session": SESSION}},
        dms=(41,),
    )
    running = mesh.MonitorState(
        self_name="sec-daybreak", state_dir=state, gateway="http://127.0.0.1:9",
        token="tok", sinks=[mesh.CodexSink("@pin")], poll_s=30, min_interval_s=0,
    )
    path.unlink()

    mesh._monitor_deliver(running)

    assert _bodies(sent) == []
    assert running.ledgers["codex:@pin"]["last_delivered_id"] == 40
    assert alerts == [1]
    assert "DELIVERY FAILED" in capsys.readouterr().err


def test_i12_interrupted_commit_resends_only_the_uncommitted_id(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = _patch_send(monkeypatch)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 0)
    state = _state(
        tmp_path, cursor=51,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 50},
            "codex:@pin": {"last_delivered_id": 50, "bound_session": SESSION},
        },
        dms=(49, 50, 51),
    )
    real = mesh._write_ledgers_atomic
    calls = {"n": 0}

    def interrupt(path, ledgers):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OSError("interrupted")
        return real(path, ledgers)

    monkeypatch.setattr(mesh, "_write_ledgers_atomic", interrupt)

    for _ in range(2):
        sent.clear()
        try:
            _run(state, "--deliver", "codex:@pin")
        except OSError:
            pass
        (state / "monitor.pid").unlink(missing_ok=True)
        text = " ".join(_bodies(sent))
        assert "--- id=51 " in text
        assert "--- id=49 " not in text and "--- id=50 " not in text
        assert json.loads((state / "ledgers.json").read_text())["codex:@pin"]["last_delivered_id"] == 50

    sent.clear()
    assert _run(state, "--deliver", "codex:@pin") == 0
    text = " ".join(_bodies(sent))
    assert "--- id=51 " in text
    assert "--- id=49 " not in text and "--- id=50 " not in text
    (state / "monitor.pid").unlink(missing_ok=True)
    assert json.loads((state / "ledgers.json").read_text())["codex:@pin"]["last_delivered_id"] == 51

    sent.clear()
    assert _run(state, "--deliver", "codex:@pin") == 0
    assert _bodies(sent) == []
    joined = " ".join(text for _thread, text in sent)
    assert "--- id=49 " not in joined and "--- id=50 " not in joined
    assert "--- id=51 " not in joined
