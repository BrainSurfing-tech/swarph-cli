"""Card #2028: switching a codex sink to codex:@pin must not replay.

An existing ``codex:<uuid>`` ledger at N already delivered through N. A new
``codex:@pin`` sink that resolves to that same uuid inherits N. A missing pin
refuses monitor start and writes no ledger. An explicit uuid sink is unchanged.
"""
import json

from swarph_cli.commands import mesh, monitor

SESSION = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
N = 50


def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARPH_SELF", "sec-daybreak")
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "tok")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(
        mesh, "_http_get_json", lambda *a, **k: (200, {"messages": []})
    )


def _pin(tmp_path, session):
    path = tmp_path / "xdg" / "swarph" / "sessions" / "sec-daybreak.codex-pin"
    path.parent.mkdir(parents=True)
    path.write_text(session + "\n")
    path.chmod(0o600)
    return path


def _dm(msg_id):
    return {"id": msg_id, "from_node": "lab-ovh", "kind": "question",
            "content": f"body {msg_id}", "read_at": None}


def _state(tmp_path, *, cursor, ledgers, dms):
    state = tmp_path / "state"
    state.mkdir()
    (state / "cursor.json").write_text(json.dumps({"last_msg_id": cursor}))
    (state / "ledgers.json").write_text(json.dumps(ledgers))
    (state / "inbox.log").write_text(
        "".join(json.dumps(_dm(i)) + "\n" for i in dms)
    )
    return state


def _run(state, *extra):
    return monitor.run_monitor(
        ["start", "--state-dir", str(state), "--as", "sec-daybreak",
         "--once", "--wake-min-interval-s", "0", *extra]
    )


def test_pin_sink_inherits_the_uuid_ledger_and_skips_delivered_ids(
    tmp_path, monkeypatch
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=N + 1,
        ledgers={f"codex:{SESSION}": {"last_delivered_id": N}},
        dms=(N - 1, N, N + 1),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert sent, "the DM above N is still owed"
    thread, text = sent[0]
    assert thread == SESSION
    assert f"--- id={N + 1} " in text
    assert f"--- id={N} " not in text
    assert f"--- id={N - 1} " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == N + 1
    assert ledgers["codex:@pin"]["bound_session"] == SESSION
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == N


def test_stale_pin_ledger_below_the_uuid_cursor_does_not_replay(
    tmp_path, monkeypatch
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=N + 1,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": N},
            "codex:@pin": {"last_delivered_id": 0, "bound_session": SESSION},
        },
        dms=(N - 1, N, N + 1),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert sent and sent[0][0] == SESSION
    text = sent[0][1]
    assert f"--- id={N + 1} " in text
    assert f"--- id={N} " not in text
    assert f"--- id={N - 1} " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == N + 1
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == N


def test_rollback_gap_raises_the_pin_cursor_to_the_same_uuid(
    tmp_path, monkeypatch
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=53,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 52},
            "codex:@pin": {"last_delivered_id": 50, "bound_session": SESSION},
            "pull": {"last_delivered_id": 100},
            f"codex:{OTHER}": {"last_delivered_id": 100},
        },
        dms=(51, 52, 53),
    )

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert sent and sent[0][0] == SESSION
    text = sent[0][1]
    assert "--- id=53 " in text
    assert "--- id=51 " not in text and "--- id=52 " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["last_delivered_id"] == 53
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 52
    assert ledgers["pull"]["last_delivered_id"] == 100
    assert ledgers[f"codex:{OTHER}"]["last_delivered_id"] == 100


def test_malformed_uuid_cursor_with_pin_at_0_refuses(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=51,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": "nope"},
            "codex:@pin": {"last_delivered_id": 0, "bound_session": SESSION},
        },
        dms=(49, 50, 51),
    )
    before = (state / "ledgers.json").read_bytes()

    rc = _run(state, "--deliver", "codex:@pin")

    err = capsys.readouterr().err
    assert rc == 2
    assert "--recover-codex-pin" in err
    assert sent == []
    assert (state / "ledgers.json").read_bytes() == before


def test_unbound_pin_at_100_without_a_uuid_ledger_refuses(
    tmp_path, monkeypatch, capsys
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=53,
        ledgers={
            "codex:@pin": {"last_delivered_id": 100},
            "pull": {"last_delivered_id": 100},
            f"codex:{OTHER}": {"last_delivered_id": 100},
        },
        dms=(51, 52, 53),
    )
    before = (state / "ledgers.json").read_bytes()

    rc = _run(state, "--deliver", "codex:@pin")

    err = capsys.readouterr().err
    assert rc == 2
    assert "--recover-codex-pin" in err
    assert sent == []
    assert (state / "ledgers.json").read_bytes() == before


def test_recover_codex_pin_rebinds_an_unbound_high_cursor(tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=53,
        ledgers={
            "codex:@pin": {"last_delivered_id": 100},
            "pull": {"last_delivered_id": 100},
            f"codex:{OTHER}": {"last_delivered_id": 100},
        },
        dms=(51, 52, 53),
    )

    assert _run(state, "--deliver", "codex:@pin", "--recover-codex-pin") == 0

    assert sent and sent[0][0] == SESSION
    text = sent[0][1]
    assert "--- id=51 " in text and "--- id=52 " in text and "--- id=53 " in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["bound_session"] == SESSION
    assert ledgers["codex:@pin"]["last_delivered_id"] == 53
    assert ledgers["pull"]["last_delivered_id"] == 100
    assert ledgers[f"codex:{OTHER}"]["last_delivered_id"] == 100


def test_first_pin_start_then_restart_both_deliver(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = tmp_path / "state"
    state.mkdir()
    (state / "cursor.json").write_text(json.dumps({"last_msg_id": 51}))
    (state / "inbox.log").write_text(json.dumps(_dm(51)) + "\n")

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert sent and sent[0][0] == SESSION
    assert "--- id=51 " in sent[0][1]
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["bound_session"] == SESSION
    assert ledgers["codex:@pin"]["last_delivered_id"] == 51
    assert f"codex:{SESSION}" not in ledgers
    assert "REFUSING" not in capsys.readouterr().err

    sent.clear()
    # --once records this process in monitor.pid and leaves it. A real second
    # process finds that pid dead. Drop the file so this restart is that case.
    (state / "monitor.pid").unlink()
    (state / "cursor.json").write_text(json.dumps({"last_msg_id": 52}))
    with (state / "inbox.log").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_dm(52)) + "\n")

    assert _run(state, "--deliver", "codex:@pin") == 0

    assert sent and sent[0][0] == SESSION
    text = sent[0][1]
    assert "--- id=52 " in text
    assert "--- id=51 " not in text
    assert "REFUSING" not in capsys.readouterr().err
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["bound_session"] == SESSION
    assert ledgers["codex:@pin"]["last_delivered_id"] == 52


def test_legacy_pin_at_0_beside_uuid_50_refuses(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=51,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 50},
            "codex:@pin": {"last_delivered_id": 0},
        },
        dms=(49, 50, 51),
    )
    before = (state / "ledgers.json").read_bytes()

    rc = _run(state, "--deliver", "codex:@pin")

    err = capsys.readouterr().err
    assert rc == 2
    assert "--recover-codex-pin" in err
    assert sent == []
    assert (state / "ledgers.json").read_bytes() == before


def test_recover_legacy_pin_at_0_beside_uuid_50_delivers_only_51(
    tmp_path, monkeypatch
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=51,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 50},
            "codex:@pin": {"last_delivered_id": 0},
        },
        dms=(49, 50, 51),
    )

    assert _run(state, "--deliver", "codex:@pin", "--recover-codex-pin") == 0

    assert sent and sent[0][0] == SESSION
    text = sent[0][1]
    assert "--- id=51 " in text
    assert "--- id=49 " not in text and "--- id=50 " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["bound_session"] == SESSION
    assert ledgers["codex:@pin"]["last_delivered_id"] == 51
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 50


def test_recover_legacy_pin_at_50_beside_uuid_52_delivers_only_53(
    tmp_path, monkeypatch
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, SESSION)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=53,
        ledgers={
            f"codex:{SESSION}": {"last_delivered_id": 52},
            "codex:@pin": {"last_delivered_id": 50},
            "pull": {"last_delivered_id": 100},
            f"codex:{OTHER}": {"last_delivered_id": 100},
        },
        dms=(51, 52, 53),
    )

    assert _run(state, "--deliver", "codex:@pin", "--recover-codex-pin") == 0

    assert sent and sent[0][0] == SESSION
    text = sent[0][1]
    assert "--- id=53 " in text
    assert "--- id=51 " not in text and "--- id=52 " not in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers["codex:@pin"]["bound_session"] == SESSION
    assert ledgers["codex:@pin"]["last_delivered_id"] == 53
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 52
    assert ledgers["pull"]["last_delivered_id"] == 100
    assert ledgers[f"codex:{OTHER}"]["last_delivered_id"] == 100


def test_recover_flag_help_documents_a_missing_uuid_ledger(capsys):
    try:
        monitor.run_monitor(["start", "--help"])
    except SystemExit as exc:
        assert exc.code in (0, None)
    out = " ".join(capsys.readouterr().out.split())
    assert "--recover-codex-pin" in out
    assert "has no ledger" in out
    assert "set to 0" in out


def test_missing_pin_refuses_start_without_a_ledger(tmp_path, monkeypatch, capsys):
    _env(monkeypatch, tmp_path)
    state = tmp_path / "state"
    state.mkdir()

    rc = _run(state, "--deliver", "codex:@pin")

    err = capsys.readouterr().err
    assert rc == 2
    assert "no codex pin for sec-daybreak" in err
    assert "No ledger was created" in err
    assert not (state / "ledgers.json").exists()
    assert not (state / "monitor.pid").exists()


def test_explicit_uuid_sink_does_not_inherit_another_ledger(
    tmp_path, monkeypatch
):
    _env(monkeypatch, tmp_path)
    _pin(tmp_path, OTHER)
    sent = []
    monkeypatch.setattr(
        mesh, "_codex_send", lambda thread, text: sent.append((thread, text)) or (True, "")
    )
    state = _state(
        tmp_path,
        cursor=3,
        ledgers={f"codex:{OTHER}": {"last_delivered_id": 80}},
        dms=(1, 2, 3),
    )

    assert _run(state, "--deliver", f"codex:{SESSION}") == 0

    assert sent and sent[0][0] == SESSION
    text = sent[0][1]
    assert "--- id=1 " in text and "--- id=2 " in text and "--- id=3 " in text
    ledgers = json.loads((state / "ledgers.json").read_text())
    assert ledgers[f"codex:{SESSION}"]["last_delivered_id"] == 3
    assert ledgers[f"codex:{OTHER}"]["last_delivered_id"] == 80
