"""Card #1732: idempotent self-outage minting, fail-closed listing, and single recovery note."""
from __future__ import annotations

import ast
import datetime
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from swarph_cli.scripts import wake_watchdog
from swarph_cli.scripts.wake_watchdog import (
    MAX_CONSECUTIVE_LIST_FAILURES,
    REALERT_SECONDS,
    SUBPROCESS_TIMEOUT,
    _handle_self_outage,
    _has_dead_wake_marker,
    _list_open_dead_wake_rows,
    _note_argv,
    _parse_iso_ts,
    _parse_minted_row_id,
    _realert_note_argv,
    _row_from_this_outage,
    load_state,
    scan,
)

NOW = 1_700_000_000.0


def _yaml(config: Path, name: str = "lab-ovh", role: str = "lab") -> None:
    directory = config / "swarph" / "cells"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{role}.yaml").write_text(
        "schema_version: v1\n"
        f"name: {name}\n"
        f"role: {role}\n"
        f'cwd: "{Path.cwd().as_posix()}"\n'
        "provider: claude\n",
        encoding="utf-8",
    )


def _cell(root: Path, name: str = "lab-ovh", *, alive: bool = False,
          proc_root: Path | None = None) -> Path:
    inbox = root / name / "mesh-sidecar" / "inbox.log"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_text("", encoding="utf-8")
    hb = inbox.parent / "channel_heartbeat.json"
    if alive:
        hb.write_text(json.dumps({"pid": 4242, "ts": time.time()}), encoding="utf-8")
        if proc_root is not None:
            (proc_root / "4242").mkdir(parents=True, exist_ok=True)
            (proc_root / "4242" / "stat").write_text(
                "4242 (child) S 111 0 0\n", encoding="utf-8")
            (proc_root / "111").mkdir(parents=True, exist_ok=True)
            (proc_root / "111" / "cmdline").write_bytes(
                b"\0".join(a.encode() for a in ["claude", "--name", "lab"]) + b"\0")
    elif hb.exists():
        hb.unlink()
    return inbox


def _fake_swarph(tmp_path: Path, gateway_path: Path) -> Path:
    """Stateful fake `swarph` CLI executable backed by a JSON gateway state file."""
    stub = tmp_path / "swarph"
    stub.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import datetime
        import json
        import os
        import sys
        from pathlib import Path

        gw_path = Path({repr(str(gateway_path))})
        gw = json.loads(gw_path.read_text(encoding="utf-8"))
        args = sys.argv[1:]
        gw.setdefault("calls", []).append(args)

        def save():
            gw_path.write_text(json.dumps(gw), encoding="utf-8")

        def flag_val(flag, default=""):
            for i, a in enumerate(args):
                if a == flag and i + 1 < len(args):
                    return args[i + 1]
                if a.startswith(flag + "="):
                    return a.split("=", 1)[1]
            return default

        if args[:2] == ["monitor", "status"]:
            raise SystemExit(0)

        if args[:3] == ["board", "obligations", "list"]:
            barrier = int(gw.get("list_barrier") or 0)
            if barrier:
                import time as _time
                waiter = gw_path.parent / f"list-waiter-{{os.getpid()}}"
                waiter.write_text("1", encoding="utf-8")
                deadline = _time.time() + float(gw.get("list_barrier_timeout") or 2)
                while _time.time() < deadline:
                    try:
                        fresh = json.loads(gw_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        fresh = {{}}
                    rows = fresh.get("obligations") or []
                    if rows:
                        gw["obligations"] = rows
                        break
                    if len(list(gw_path.parent.glob("list-waiter-*"))) >= barrier:
                        _time.sleep(0.05)
                        try:
                            fresh = json.loads(gw_path.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            fresh = {{}}
                        gw["obligations"] = fresh.get("obligations") or []
                        break
                    _time.sleep(0.02)
            save()
            override = gw.get("list_override")
            if override is not None:
                if override.get("stdout"):
                    sys.stdout.write(override["stdout"])
                if override.get("stderr"):
                    sys.stderr.write(override["stderr"])
                raise SystemExit(int(override.get("rc", 0)))
            print(json.dumps({{"obligations": gw.get("obligations", [])}}))
            raise SystemExit(0)

        if args[:4] == ["board", "cards", "ask", "729"]:
            if gw.get("ask_markers"):
                (gw_path.parent / f"ask-marker-{{os.getpid()}}").write_text(
                    "1", encoding="utf-8")
            if gw.get("ask_store", True) is False:
                save()
                raise SystemExit(int(gw.get("ask_rc", 0)))
            next_id = int(gw.get("next_id", 1))
            gw["next_id"] = next_id + 1
            row = {{
                "id": next_id,
                "card_id": 729,
                "holder": flag_val("--holder"),
                "status": "open",
                "created_by": flag_val("--as"),
                "accept": flag_val("--accept"),
                "taken_at": "2026-11-21T00:00:00Z",
            }}
            if gw.get("stamp_created_at"):
                now_val = float(os.environ.get("WAKE_WATCHDOG_NOW", "0") or 0)
                row["created_at"] = datetime.datetime.fromtimestamp(
                    now_val, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            gw.setdefault("obligations", []).append(row)
            save()
            print(f"minted #{{next_id}}")
            raise SystemExit(int(gw.get("ask_rc", 0)))

        if args[:4] == ["board", "cards", "say", "729"]:
            gw.setdefault("notes", []).append({{
                "kind": flag_val("--kind"),
                "to": flag_val("--to"),
                "as": flag_val("--as"),
                "content": flag_val("--content"),
            }})
            save()
            print("posted")
            raise SystemExit(int(gw.get("say_rc", 0)))

        if args[:2] == ["mesh", "send"]:
            gw.setdefault("dms", []).append({{
                "to": args[2] if len(args) > 2 else "",
                "as": flag_val("--as"),
                "kind": flag_val("--kind"),
                "content": flag_val("--content"),
            }})
            save()
            print("sent")
            raise SystemExit(int(gw.get("dm_rc", 0)))

        if args[:3] == ["board", "obligations", "withdraw"]:
            oid = args[3]
            for row in gw.get("obligations", []):
                if str(row.get("id")) == str(oid):
                    row["status"] = "withdrawn"
            gw.setdefault("withdrawn", []).append(str(oid))
            save()
            print(f"withdrawn #{{oid}}")
            raise SystemExit(0)

        save()
        raise SystemExit(0)
    """), encoding="utf-8")
    stub.chmod(0o755)
    return stub


def _base_env(tmp_path: Path, root: Path, state_path: Path, stub: Path,
              now: float) -> dict[str, str]:
    env = {
        **os.environ,
        "PYTHONPATH": os.path.abspath("src"),
        "SWARPH_STATE_ROOT": str(root),
        "WAKE_WATCHDOG_STATE": str(state_path),
        "WAKE_WATCHDOG_NOW": str(now),
        "WAKE_WATCHDOG_PROC": str(tmp_path / "proc"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "SWARPH_BIN": str(stub),
    }
    env.pop("SWARPH_SELF", None)
    env.pop("MESH_GATEWAY_URL", None)
    return env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_ask_commits_then_exits_1_for_70_passes_mints_exactly_one_row(tmp_path, monkeypatch):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({"obligations": [], "ask_rc": 1, "next_id": 1}), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)

    monkeypatch.setenv("SWARPH_STATE_ROOT", str(root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(state_path))
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(tmp_path / "proc"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SWARPH_BIN", str(stub))
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "")

    argv = ["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]
    rcs: list[int] = []
    for i in range(70):
        monkeypatch.setenv("WAKE_WATCHDOG_NOW", str(NOW + i * 120.0))
        rcs.append(wake_watchdog.main(argv))

    assert rcs[0] == 1
    assert rcs[1] == 0
    assert all(rc == 0 for rc in rcs[1:])

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["lab-ovh"]["outage"] is True
    assert saved["lab-ovh"]["outage_row"] == 1
    assert saved["lab-ovh"]["alerted_at"] == NOW + 120.0

    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1
    ask_calls = [c for c in gw["calls"] if c[:4] == ["board", "cards", "ask", "729"]]
    say_calls = [c for c in gw["calls"] if c[:4] == ["board", "cards", "say", "729"]]
    assert len(ask_calls) == 1
    assert len(say_calls) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_67_preexisting_open_rows_recovery_sends_exactly_one_note(tmp_path):
    root = tmp_path / "state"
    proc_root = tmp_path / "proc"
    _cell(root, "lab-ovh", alive=True, proc_root=proc_root)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"outage": True, "alerted_at": NOW - 100.0, "missing_since": NOW - 200.0},
    }), encoding="utf-8")
    obligations = [
        {
            "id": row_id,
            "card_id": 729,
            "holder": "commander",
            "status": "open",
            "created_by": "lab-ovh",
            "accept": "WAKE-DEAD lab-ovh",
            "taken_at": "2026-11-21T00:00:00Z",
        }
        for row_id in range(6221, 6288)
    ]
    obligations.append({
        "id": 9999,
        "card_id": 729,
        "holder": "commander",
        "status": "open",
        "created_by": "other-cell",
        "accept": "WAKE-DEAD other-cell",
        "taken_at": "2026-11-21T00:00:00Z",
    })
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({"obligations": obligations}), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    env = _base_env(tmp_path, root, state_path, stub, NOW)
    cmd = [sys.executable, "-m", "swarph_cli.scripts.wake_watchdog",
           "--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]

    first = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert first.returncode == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    say_calls = [c for c in gw["calls"] if c[:4] == ["board", "cards", "say", "729"]]
    assert len(say_calls) == 1
    assert len(gw["notes"]) == 1
    note = gw["notes"][0]
    assert note["kind"] == "status"
    assert note["to"] == "commander"
    for row_id in range(6221, 6288):
        assert f"#{row_id}" in note["content"]
    assert "#9999" not in note["content"]

    second = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    third = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert second.returncode == 0
    assert third.returncode == 0
    gw_after = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len([c for c in gw_after["calls"] if c[:4] == ["board", "cards", "say", "729"]]) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_realert_past_six_hours_adds_note_and_mints_nothing_new(tmp_path):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    alerted_at = 1000.0
    state_path.write_text(json.dumps({
        "lab-ovh": {
            "missing_since": 0.0,
            "outage": True,
            "alerted_at": alerted_at,
            "outage_row": 42,
        },
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [{
            "id": 42,
            "card_id": 729,
            "holder": "commander",
            "status": "open",
            "created_by": "lab-ovh",
            "accept": "WAKE-DEAD lab-ovh",
            "taken_at": "2026-11-21T00:00:00Z",
        }],
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    t1 = alerted_at + REALERT_SECONDS + 1.0
    env = _base_env(tmp_path, root, state_path, stub, t1)
    cmd = [sys.executable, "-m", "swarph_cli.scripts.wake_watchdog",
           "--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1
    assert gw["obligations"][0]["id"] == 42
    assert [c for c in gw["calls"] if c[:4] == ["board", "cards", "ask", "729"]] == []
    say_calls = [c for c in gw["calls"] if c[:4] == ["board", "cards", "say", "729"]]
    assert len(say_calls) == 1
    assert gw["notes"][0]["kind"] == "status"
    assert gw["notes"][0]["to"] == "commander"
    assert "#42" in gw["notes"][0]["content"]
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["lab-ovh"]["alerted_at"] == t1

    env["WAKE_WATCHDOG_NOW"] = str(t1 + 120.0)
    follow = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert follow.returncode == 0
    gw2 = json.loads(gw_path.read_text(encoding="utf-8"))
    assert [c for c in gw2["calls"] if c[:4] == ["board", "cards", "ask", "729"]] == []
    assert len([c for c in gw2["calls"] if c[:4] == ["board", "cards", "say", "729"]]) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
@pytest.mark.parametrize(
    "override",
    [
        {"rc": 1, "stdout": "", "stderr": "gateway timeout"},
        {"rc": 0, "stdout": "{not-json", "stderr": ""},
        {"rc": 0, "stdout": "", "stderr": ""},
        {"rc": 0, "stdout": "{}", "stderr": ""},
    ],
    ids=["rc1-error", "invalid-json", "empty-stdout", "missing-obligations-key"],
)
def test_failing_listing_mints_nothing_and_logs_why(tmp_path, override):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [],
        "list_override": override,
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    env = _base_env(tmp_path, root, state_path, stub, NOW)

    proc = subprocess.run(
        [sys.executable, "-m", "swarph_cli.scripts.wake_watchdog",
         "--as", "lab-ovh", "--escalate", "drop-on-meta-edge"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 1
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert [c for c in gw["calls"] if c[:4] == ["board", "cards", "ask", "729"]] == []
    assert gw["obligations"] == []
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["lab-ovh"].get("outage") is not True
    assert "not minting dead-wake row" in proc.stderr
    assert "obligations list" in proc.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_recovery_with_multiple_untaken_rows_withdraws_all_and_sends_one_note(tmp_path):
    root = tmp_path / "state"
    proc_root = tmp_path / "proc"
    _cell(root, "lab-ovh", alive=True, proc_root=proc_root)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"outage": True, "alerted_at": NOW - 100.0, "missing_since": NOW - 200.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [
            {
                "id": oid,
                "card_id": 729,
                "holder": "commander",
                "status": "open",
                "created_by": "lab-ovh",
                "accept": "WAKE-DEAD lab-ovh",
            }
            for oid in (101, 102, 103)
        ],
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    env = _base_env(tmp_path, root, state_path, stub, NOW)

    proc = subprocess.run(
        [sys.executable, "-m", "swarph_cli.scripts.wake_watchdog",
         "--as", "lab-ovh", "--escalate", "drop-on-meta-edge"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    say_calls = [c for c in gw["calls"] if c[:4] == ["board", "cards", "say", "729"]]
    assert len(say_calls) == 1
    assert len(gw["notes"]) == 1
    for oid in (101, 102, 103):
        assert f"#{oid}" in gw["notes"][0]["content"]
    assert gw["withdrawn"] == ["101", "102", "103"]


# ── Cross-platform unit tests (run on Windows and POSIX) ────────────────────


def test_parse_minted_row_id_variants():
    assert _parse_minted_row_id("minted #42\nmore") == 42
    assert _parse_minted_row_id("\n  #907 created\n") == 907
    assert _parse_minted_row_id("created without hash") is None
    assert _parse_minted_row_id("") is None


def test_note_argv_single_and_multi_row_formatting():
    when = datetime.datetime.fromtimestamp(
        NOW, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    single = _note_argv("swarph", "cell-a", "/tmp/tok", 42, when)
    assert f"cell-a DM wake recovered at {when}; dead-wake row #42 can be dismissed" in single
    assert single[-2:] == ["--token-file", "/tmp/tok"]

    multi = _note_argv("swarph", "cell-a", "", [10, 11, 12], when)
    assert (f"cell-a DM wake recovered at {when}; "
            "dead-wake rows #10, #11, #12 can be dismissed") in multi
    assert "--token-file" not in multi


def test_realert_note_argv_includes_row_and_token_file():
    argv = _realert_note_argv("swarph", "cell-a", "/tmp/tok", 55, "2026-11-21 00:00:00Z")
    assert argv[:6] == ["swarph", "board", "cards", "say", "729", "--kind"]
    content = argv[argv.index("--content") + 1]
    assert content.startswith("still open (row #55): cell-a DM wake dead since 2026-11-21 00:00:00Z")
    assert argv[-2:] == ["--token-file", "/tmp/tok"]


@pytest.mark.parametrize(
    "outcome",
    [
        OSError("missing binary"),
        subprocess.CompletedProcess([], 1, stdout="", stderr="boom"),
        subprocess.CompletedProcess([], 0, stdout="   ", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="{bad", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="[]", stderr=""),
        subprocess.CompletedProcess([], 0, stdout='{"obligations": "nope"}', stderr=""),
    ],
)
def test_list_open_dead_wake_rows_fails_closed(monkeypatch, capsys, outcome):
    def fake_run(argv, **_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(wake_watchdog.subprocess, "run", fake_run)
    assert _list_open_dead_wake_rows("swarph", "cell-a", "") is None
    assert capsys.readouterr().err.strip() != ""


def test_list_open_dead_wake_rows_filters_to_matching_rows(monkeypatch):
    payload = {
        "obligations": [
            {"id": 1, "card_id": 729, "holder": "commander", "status": "open",
             "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"},
            {"id": 2, "card_id": "729", "holder": "commander", "status": None,
             "created_by": "cell-a", "accept": "prefix WAKE-DEAD cell-a"},
            {"id": 3, "card_id": 730, "holder": "commander", "status": "open",
             "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"},
            {"id": 4, "card_id": 729, "holder": "cell-a", "status": "open",
             "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"},
            {"id": 5, "card_id": 729, "holder": "commander", "status": "closed",
             "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"},
            {"id": 6, "card_id": 729, "holder": "commander", "status": "open",
             "created_by": "other", "accept": "WAKE-DEAD cell-a"},
            {"id": 7, "card_id": 729, "holder": "commander", "status": "open",
             "created_by": "cell-a", "accept": "WAKE-DEAD other"},
            {"id": 0, "card_id": 729, "holder": "commander", "status": "open",
             "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"},
        ]
    }
    monkeypatch.setattr(
        wake_watchdog.subprocess, "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr=""),
    )
    rows = _list_open_dead_wake_rows("swarph", "cell-a", "")
    assert [r["id"] for r in rows] == [1, 2]


def test_handle_self_outage_adopt_realert_and_fail_closed(tmp_path, monkeypatch, capsys):
    state_path = tmp_path / "wake.json"
    inbox = str(tmp_path / "cell-a" / "mesh-sidecar" / "inbox.log")

    # 1. Fail closed when listing fails
    monkeypatch.setattr(wake_watchdog, "_list_open_dead_wake_rows", lambda *_a: None)
    state: dict = {}
    assert _handle_self_outage("swarph", "cell-a", "", inbox, 100.0, state, state_path) is False
    assert state["cell-a"].get("outage") is not True
    assert "open-row listing failed" in capsys.readouterr().err

    # 2a. Silent adoption when an open row is from this outage and outage is False
    calls: list[list[str]] = []
    state = {"cell-a": {"missing_since": 150.0, "mint_attempted_at": 180.0}}
    monkeypatch.setattr(
        wake_watchdog, "_list_open_dead_wake_rows",
        lambda *_a: [{"id": 77, "card_id": 729, "holder": "commander",
                      "status": "open", "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"}],
    )
    monkeypatch.setattr(
        wake_watchdog.subprocess, "run",
        lambda argv, **_kw: (calls.append(list(argv)), subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))[1],
    )
    assert _handle_self_outage("swarph", "cell-a", "", inbox, 200.0, state, state_path) is True
    assert calls == []
    assert state["cell-a"]["outage"] is True
    assert state["cell-a"]["outage_row"] == 77
    assert state["cell-a"]["alerted_at"] == 200.0
    assert "from this outage already open" in capsys.readouterr().err

    # 2b. Older open row (created before missing_since) sends one note and clears noted mark
    state = {"cell-a": {"missing_since": 1_700_000_000.0, "noted": [77, 999]}}
    monkeypatch.setattr(
        wake_watchdog, "_list_open_dead_wake_rows",
        lambda *_a: [{"id": 77, "card_id": 729, "holder": "commander",
                      "status": "open", "created_by": "cell-a", "accept": "WAKE-DEAD cell-a",
                      "created_at": "2023-11-14T00:00:00Z"}],
    )
    assert _handle_self_outage("swarph", "cell-a", "", inbox, 250.0, state, state_path) is True
    assert len(calls) == 1
    assert calls[0][:4] == ["swarph", "board", "cards", "say"]
    assert "#77" in calls[0][calls[0].index("--content") + 1]
    assert state["cell-a"]["outage"] is True
    assert state["cell-a"]["outage_row"] == 77
    assert state["cell-a"]["alerted_at"] == 250.0
    assert state["cell-a"]["noted"] == [999]
    assert "older open dead-wake row #77" in capsys.readouterr().err

    # 3. Re-alert when outage is already True sends a note referencing outage_row
    calls.clear()
    monkeypatch.setattr(
        wake_watchdog, "_list_open_dead_wake_rows",
        lambda *_a: [
            {"id": 60, "card_id": 729, "holder": "commander", "status": "open",
             "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"},
            {"id": 77, "card_id": 729, "holder": "commander", "status": "open",
             "created_by": "cell-a", "accept": "WAKE-DEAD cell-a"},
        ],
    )
    assert _handle_self_outage("swarph", "cell-a", "", inbox, 300.0, state, state_path) is True
    assert len(calls) == 1
    assert calls[0][:4] == ["swarph", "board", "cards", "say"]
    assert "#77" in calls[0][calls[0].index("--content") + 1]
    assert state["cell-a"]["alerted_at"] == 300.0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
@pytest.mark.parametrize("stamp_created_at", [False, True])
def test_second_outage_with_older_open_row_notifies_and_announces_second_recovery(
    tmp_path, monkeypatch, stamp_created_at
):
    root = tmp_path / "state"
    proc_root = tmp_path / "proc"
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [],
        "next_id": 1,
        "stamp_created_at": stamp_created_at,
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)

    monkeypatch.setenv("SWARPH_STATE_ROOT", str(root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(state_path))
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(proc_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SWARPH_BIN", str(stub))
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "")

    argv = ["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]

    def run_pass(ts: float) -> int:
        monkeypatch.setenv("WAKE_WATCHDOG_NOW", str(ts))
        return wake_watchdog.main(argv)

    # Phase 1: dead 4 passes -> 1 row minted, 0 notes
    _cell(root, "lab-ovh", alive=False)
    for i in range(4):
        assert run_pass(NOW + i * 120.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1
    assert gw.get("notes", []) == []

    # Phase 2: alive 3 passes -> 1 recovery note naming #1, row #1 stays open
    _cell(root, "lab-ovh", alive=True, proc_root=proc_root)
    for i in range(4, 7):
        assert run_pass(NOW + i * 120.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1
    assert len(gw["notes"]) == 1
    assert "recovered" in gw["notes"][0]["content"]
    assert "#1" in gw["notes"][0]["content"]
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["lab-ovh"]["noted"] == [1]

    # Phase 3: dead again 4 passes with row #1 still open -> 0 new rows, 1 note, noted cleared
    _cell(root, "lab-ovh", alive=False)
    for i in range(7, 11):
        assert run_pass(NOW + i * 120.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1
    assert len(gw["notes"]) == 2
    assert "#1" in gw["notes"][1]["content"]
    assert "still open" in gw["notes"][1]["content"]
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["lab-ovh"]["noted"] == []

    # Phase 4: alive again 3 passes -> 1 second recovery note naming #1, no repeat
    _cell(root, "lab-ovh", alive=True, proc_root=proc_root)
    for i in range(11, 14):
        assert run_pass(NOW + i * 120.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["notes"]) == 3
    assert "recovered" in gw["notes"][2]["content"]
    assert "#1" in gw["notes"][2]["content"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_stored_then_failed_recovery_and_realert_notes_are_not_resent(tmp_path, monkeypatch):
    # (a) 67 open rows, say_rc=1 after storing, 6 recovery passes -> 3 recovery notes
    root_a = tmp_path / "state_a"
    proc_a = tmp_path / "proc_a"
    _cell(root_a, "lab-ovh", alive=True, proc_root=proc_a)
    _yaml(tmp_path / "config_a")
    state_a = tmp_path / "wake_a.json"
    state_a.write_text(json.dumps({
        "lab-ovh": {"outage": True, "alerted_at": NOW - 100.0, "missing_since": NOW - 200.0},
    }), encoding="utf-8")
    obligations_a = [
        {
            "id": row_id,
            "card_id": 729,
            "holder": "commander",
            "status": "open",
            "created_by": "lab-ovh",
            "accept": "WAKE-DEAD lab-ovh",
            "taken_at": "2026-11-21T00:00:00Z",
        }
        for row_id in range(6221, 6288)
    ]
    gw_a = tmp_path / "gw_a.json"
    gw_a.write_text(json.dumps({"obligations": obligations_a, "say_rc": 1}), encoding="utf-8")
    stub_a = _fake_swarph(tmp_path, gw_a)
    env_a = _base_env(tmp_path, root_a, state_a, stub_a, NOW)
    env_a["WAKE_WATCHDOG_PROC"] = str(proc_a)
    env_a["XDG_CONFIG_HOME"] = str(tmp_path / "config_a")
    cmd = [sys.executable, "-m", "swarph_cli.scripts.wake_watchdog",
           "--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]
    for i in range(6):
        env_a["WAKE_WATCHDOG_NOW"] = str(NOW + i * 120.0)
        proc = subprocess.run(cmd, env=env_a, capture_output=True, text=True, check=False)
        assert proc.returncode == 0
    gw_a_after = json.loads(gw_a.read_text(encoding="utf-8"))
    assert len(gw_a_after["notes"]) == 3

    # (b) 1 open row, past 6h re-alert, say_rc=1 after storing, 10 dead passes -> 3 re-alerts, 0 new rows
    root_b = tmp_path / "state_b"
    _cell(root_b, "lab-ovh", alive=False)
    _yaml(tmp_path / "config_b")
    state_b = tmp_path / "wake_b.json"
    alerted_at = 1000.0
    state_b.write_text(json.dumps({
        "lab-ovh": {
            "missing_since": 0.0,
            "outage": True,
            "alerted_at": alerted_at,
            "outage_row": 42,
        },
    }), encoding="utf-8")
    gw_b = tmp_path / "gw_b.json"
    gw_b.write_text(json.dumps({
        "obligations": [{
            "id": 42,
            "card_id": 729,
            "holder": "commander",
            "status": "open",
            "created_by": "lab-ovh",
            "accept": "WAKE-DEAD lab-ovh",
            "taken_at": "2026-11-21T00:00:00Z",
        }],
        "say_rc": 1,
    }), encoding="utf-8")
    stub_b = _fake_swarph(tmp_path, gw_b)
    t1 = alerted_at + REALERT_SECONDS + 1.0
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(root_b))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(state_b))
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(tmp_path / "proc_b"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config_b"))
    monkeypatch.setenv("SWARPH_BIN", str(stub_b))
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "")

    argv = ["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]
    rcs: list[int] = []
    for i in range(10):
        monkeypatch.setenv("WAKE_WATCHDOG_NOW", str(t1 + i * 120.0))
        rcs.append(wake_watchdog.main(argv))
    assert rcs[:3] == [1, 1, 1]
    assert all(rc == 0 for rc in rcs[3:])
    gw_b_after = json.loads(gw_b.read_text(encoding="utf-8"))
    assert len(gw_b_after["notes"]) == 3
    assert len(gw_b_after["obligations"]) == 1
    assert [c for c in gw_b_after["calls"] if c[:4] == ["board", "cards", "ask", "729"]] == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_n_consecutive_failed_listings_then_one_mint(tmp_path, monkeypatch, capsys):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [],
        "next_id": 1,
        "ask_rc": 1,
        "list_override": {"rc": 1, "stdout": "", "stderr": "gateway error"},
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)

    monkeypatch.setenv("SWARPH_STATE_ROOT", str(root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(state_path))
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(tmp_path / "proc"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SWARPH_BIN", str(stub))
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "")

    argv = ["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]

    for i in range(MAX_CONSECUTIVE_LIST_FAILURES):
        monkeypatch.setenv("WAKE_WATCHDOG_NOW", str(NOW + i * 120.0))
        rc = wake_watchdog.main(argv)
        assert rc == 1
        err = capsys.readouterr().err
        assert f"({i + 1}/{MAX_CONSECUTIVE_LIST_FAILURES})" in err

    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert gw["obligations"] == []

    # Pass MAX_CONSECUTIVE_LIST_FAILURES + 1: cap exceeded -> mints once (even with ask_rc=1)
    monkeypatch.setenv("WAKE_WATCHDOG_NOW", str(NOW + MAX_CONSECUTIVE_LIST_FAILURES * 120.0))
    rc_cap = wake_watchdog.main(argv)
    assert rc_cap == 1
    err_cap = capsys.readouterr().err
    assert f"cap={MAX_CONSECUTIVE_LIST_FAILURES}" in err_cap
    assert "minting once despite listing failure" in err_cap

    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1

    # Two more stored-then-failed asks, then the 3-attempt cap holds.
    for extra in range(2):
        monkeypatch.setenv(
            "WAKE_WATCHDOG_NOW",
            str(NOW + (MAX_CONSECUTIVE_LIST_FAILURES + 1 + extra) * 120.0),
        )
        assert wake_watchdog.main(argv) == 1

    gw_capped = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw_capped["obligations"]) == 3

    for i in range(10):
        monkeypatch.setenv(
            "WAKE_WATCHDOG_NOW",
            str(NOW + (MAX_CONSECUTIVE_LIST_FAILURES + 4 + i) * 120.0),
        )
        assert wake_watchdog.main(argv) == 0
        assert "fallback mint already attempted" not in capsys.readouterr().err

    gw_final = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw_final["obligations"]) == 3
    ask_calls = [c for c in gw_final["calls"] if c[:4] == ["board", "cards", "ask", "729"]]
    assert len(ask_calls) == 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_longer_cell_name_row_is_not_adopted(tmp_path):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    recent_iso = datetime.datetime.fromtimestamp(
        NOW - 60.0, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "next_id": 100,
        "obligations": [
            {
                "id": 11,
                "card_id": 729,
                "holder": "commander",
                "status": "open",
                "created_by": "lab-ovh",
                "accept": "WAKE-DEAD lab-ovh-2",
                "created_at": recent_iso,
            },
            {
                "id": 12,
                "card_id": 729,
                "holder": "commander",
                "status": "open",
                "created_by": "lab-ovh",
                "accept": "WAKE-DEAD lab-ovh2",
                "created_at": recent_iso,
            },
        ],
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    env = _base_env(tmp_path, root, state_path, stub, NOW)
    proc = subprocess.run(
        [sys.executable, "-m", "swarph_cli.scripts.wake_watchdog",
         "--as", "lab-ovh", "--escalate", "drop-on-meta-edge"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    ask_calls = [c for c in gw["calls"] if c[:4] == ["board", "cards", "ask", "729"]]
    assert len(ask_calls) == 1
    assert len(gw["obligations"]) == 3
    assert gw["obligations"][-1]["id"] == 100
    assert gw["obligations"][-1]["accept"] == "WAKE-DEAD lab-ovh"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
@pytest.mark.parametrize("dm_rc", [1, 0], ids=["dm-and-say-fail", "dm-ok-say-fail"])
def test_10_passes_stored_then_failed_peer_sends_send_each_channel_once(
    tmp_path, monkeypatch, dm_rc
):
    root = tmp_path / "state"
    _cell(root, "peer-cell", alive=False)
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "peer-cell": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [],
        "dm_rc": dm_rc,
        "say_rc": 1,
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)

    monkeypatch.setenv("SWARPH_STATE_ROOT", str(root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(state_path))
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(tmp_path / "proc"))
    monkeypatch.setenv("SWARPH_BIN", str(stub))
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "")

    argv = ["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]
    rcs: list[int] = []
    for i in range(10):
        monkeypatch.setenv("WAKE_WATCHDOG_NOW", str(NOW + i * 120.0))
        rcs.append(wake_watchdog.main(argv))

    assert rcs[:3] == [1, 1, 1]
    assert all(rc == 0 for rc in rcs[3:])
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    peer_dms = [d for d in gw["dms"] if d["to"] == "peer-cell"]
    esc_dms = [d for d in gw["dms"] if d["to"] == "drop-on-meta-edge"]
    card_notes = [n for n in gw["notes"] if n["to"] == "peer-cell"]
    assert len(card_notes) == 3
    if dm_rc == 1:
        assert len(peer_dms) == 3
        assert len(esc_dms) == 3
    else:
        assert len(peer_dms) == 1
        assert len(esc_dms) == 1


# ── Additional cross-platform unit tests ────────────────────────────────────


def test_has_dead_wake_marker_exact_whole_token():
    assert _has_dead_wake_marker("WAKE-DEAD cell-a", "cell-a") is True
    assert _has_dead_wake_marker("prefix WAKE-DEAD cell-a (old)", "cell-a") is True
    assert _has_dead_wake_marker("WAKE-DEAD cell-a-2", "cell-a") is False
    assert _has_dead_wake_marker("WAKE-DEAD cell-a2", "cell-a") is False
    assert _has_dead_wake_marker("WAKE-DEAD cell-a_2", "cell-a") is False
    assert _has_dead_wake_marker("WAKE-DEAD cell-a.2", "cell-a") is False
    assert _has_dead_wake_marker("XWAKE-DEAD cell-a", "cell-a") is False
    assert _has_dead_wake_marker(None, "cell-a") is False
    assert _has_dead_wake_marker("WAKE-DEAD cell-a", "") is False


def test_parse_iso_ts_variants():
    z_ts = _parse_iso_ts("2026-11-21T00:00:00Z")
    plus_ts = _parse_iso_ts("2026-11-21T00:00:00+00:00")
    naive_ts = _parse_iso_ts("2026-11-21T00:00:00")
    assert z_ts is not None
    assert z_ts == plus_ts == naive_ts
    assert _parse_iso_ts(1234) == 1234.0
    assert _parse_iso_ts(1234.5) == 1234.5
    assert _parse_iso_ts(True) is None
    assert _parse_iso_ts("") is None
    assert _parse_iso_ts("not-a-timestamp") is None
    assert _parse_iso_ts(None) is None


def test_row_from_this_outage_variants():
    t0 = 1_700_000_000.0
    iso_before = datetime.datetime.fromtimestamp(
        t0 - 60.0, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    iso_equal = datetime.datetime.fromtimestamp(
        t0, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    iso_after = datetime.datetime.fromtimestamp(
        t0 + 60.0, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    assert _row_from_this_outage({"created_at": iso_after}, {"missing_since": t0}) is True
    assert _row_from_this_outage({"created_at": iso_equal}, {"missing_since": t0}) is True
    assert _row_from_this_outage({"created_at": iso_before}, {"missing_since": t0}) is False
    assert _row_from_this_outage({}, {"missing_since": t0, "mint_attempted_at": t0 + 10.0}) is True
    assert _row_from_this_outage({}, {"missing_since": t0, "mint_attempted_at": t0 - 10.0}) is False
    assert _row_from_this_outage({}, {"mint_attempted_at": t0}) is True
    assert _row_from_this_outage({}, {"missing_since": t0}) is False
    assert _row_from_this_outage({}, {}) is False


def test_list_open_dead_wake_rows_token_file_and_timeout(monkeypatch, capsys):
    seen_argv: list[list[str]] = []

    def ok_run(argv, **_kwargs):
        seen_argv.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout='{"obligations": []}', stderr="")

    monkeypatch.setattr(wake_watchdog.subprocess, "run", ok_run)
    assert _list_open_dead_wake_rows("swarph", "cell-a", "/tmp/tok") == []
    assert seen_argv[0][-2:] == ["--token-file", "/tmp/tok"]

    def timeout_run(argv, **_kwargs):
        raise subprocess.TimeoutExpired(argv, SUBPROCESS_TIMEOUT)

    monkeypatch.setattr(wake_watchdog.subprocess, "run", timeout_run)
    assert _list_open_dead_wake_rows("swarph", "cell-a", "") is None
    assert "timed out" in capsys.readouterr().err


def test_load_state_and_scan_handle_non_dict_state(tmp_path):
    state_path = tmp_path / "wake.json"
    state_path.write_text("[]", encoding="utf-8")
    assert load_state(state_path) == {}
    state_path.write_text('"str"', encoding="utf-8")
    assert load_state(state_path) == {}

    inbox = tmp_path / "cell-a" / "mesh-sidecar" / "inbox.log"
    inbox.parent.mkdir(parents=True)
    inbox.write_text("", encoding="utf-8")
    state = {"cell-a": ["bad"]}
    assert scan({"cell-a": str(inbox)}, [], state, now=100.0) == []
    assert isinstance(state["cell-a"], dict)
    assert state["cell-a"]["missing_since"] == 100.0


def test_every_subprocess_run_passes_timeout():
    src_path = Path("src/swarph_cli/scripts/wake_watchdog.py")
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_subproc_run = (
            isinstance(func, ast.Attribute)
            and func.attr == "run"
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
        )
        is_runner = isinstance(func, ast.Name) and func.id == "runner"
        is_proc_limit = (
            isinstance(func, ast.Attribute)
            and func.attr == "call"
            and isinstance(func.value, ast.Name)
            and func.value.id == "proc_limit"
        )
        if is_subproc_run or is_runner or is_proc_limit:
            calls.append(node)
            kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
            assert "timeout" in kw_names, f"missing timeout= at line {node.lineno}"
    assert len(calls) >= 5


def _watch_env(monkeypatch, tmp_path, root, state_path, stub):
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(root))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(state_path))
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(tmp_path / "proc"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SWARPH_BIN", str(stub))
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.setattr(wake_watchdog, "_listing", lambda _argv: "")


_ARGV = ["--as", "lab-ovh", "--escalate", "drop-on-meta-edge"]


def _pass(monkeypatch, when: float) -> int:
    monkeypatch.setenv("WAKE_WATCHDOG_NOW", str(when))
    return wake_watchdog.main(_ARGV)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_failed_send_is_retried_on_the_next_passes_up_to_three_times(tmp_path, monkeypatch):
    """A non-zero exit is retried on the next passes, and stops at 3."""
    root = tmp_path / "peer-state"
    _cell(root, "peer-cell", alive=False)
    state_path = tmp_path / "peer-wake.json"
    state_path.write_text(json.dumps({
        "peer-cell": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "peer-gw.json"
    gw_path.write_text(json.dumps({
        "obligations": [], "dm_rc": 1, "say_rc": 1,
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    _watch_env(monkeypatch, tmp_path, root, state_path, stub)
    for i in range(4):
        _pass(monkeypatch, NOW + i * 120.0)
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len([d for d in gw["dms"] if d["to"] == "peer-cell"]) == 3
    assert len([d for d in gw["dms"] if d["to"] == "drop-on-meta-edge"]) == 3
    assert len([n for n in gw["notes"] if n["to"] == "peer-cell"]) == 3

    root_r = tmp_path / "recovery-state"
    proc_r = tmp_path / "recovery-proc"
    _cell(root_r, "lab-ovh", alive=True, proc_root=proc_r)
    _yaml(tmp_path / "recovery-config")
    state_r = tmp_path / "recovery-wake.json"
    state_r.write_text(json.dumps({
        "lab-ovh": {"outage": True, "alerted_at": NOW - 100.0, "missing_since": NOW - 200.0},
    }), encoding="utf-8")
    gw_r = tmp_path / "recovery-gw.json"
    gw_r.write_text(json.dumps({
        "obligations": [{
            "id": 42, "card_id": 729, "holder": "commander", "status": "open",
            "created_by": "lab-ovh", "accept": "WAKE-DEAD lab-ovh",
            "taken_at": "2026-11-21T00:00:00Z",
        }],
        "say_rc": 1,
    }), encoding="utf-8")
    stub_r = _fake_swarph(tmp_path, gw_r)
    _watch_env(monkeypatch, tmp_path, root_r, state_r, stub_r)
    monkeypatch.setenv("WAKE_WATCHDOG_PROC", str(proc_r))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "recovery-config"))
    for i in range(4):
        assert _pass(monkeypatch, NOW + i * 120.0) == 0
    notes_r = json.loads(gw_r.read_text(encoding="utf-8"))["notes"]
    assert len(notes_r) == 3

    root_a = tmp_path / "realert-state"
    _cell(root_a, "lab-ovh", alive=False)
    _yaml(tmp_path / "realert-config")
    state_a = tmp_path / "realert-wake.json"
    alerted_at = 1000.0
    state_a.write_text(json.dumps({
        "lab-ovh": {
            "missing_since": 0.0, "outage": True,
            "alerted_at": alerted_at, "outage_row": 42,
        },
    }), encoding="utf-8")
    gw_a = tmp_path / "realert-gw.json"
    gw_a.write_text(json.dumps({
        "obligations": [{
            "id": 42, "card_id": 729, "holder": "commander", "status": "open",
            "created_by": "lab-ovh", "accept": "WAKE-DEAD lab-ovh",
            "taken_at": "2026-11-21T00:00:00Z",
        }],
        "say_rc": 1,
    }), encoding="utf-8")
    stub_a = _fake_swarph(tmp_path, gw_a)
    _watch_env(monkeypatch, tmp_path, root_a, state_a, stub_a)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "realert-config"))
    t1 = alerted_at + REALERT_SECONDS + 1.0
    for i in range(4):
        _pass(monkeypatch, t1 + i * 120.0)
    gw_after = json.loads(gw_a.read_text(encoding="utf-8"))
    assert len(gw_after["notes"]) == 3
    assert [c for c in gw_after["calls"] if c[:4] == ["board", "cards", "ask", "729"]] == []

    root_ok = tmp_path / "ok-state"
    _cell(root_ok, "peer-cell", alive=False)
    state_ok = tmp_path / "ok-wake.json"
    state_ok.write_text(json.dumps({
        "peer-cell": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_ok = tmp_path / "ok-gw.json"
    gw_ok.write_text(json.dumps({"obligations": [], "dm_rc": 0, "say_rc": 0}), encoding="utf-8")
    stub_ok = _fake_swarph(tmp_path, gw_ok)
    _watch_env(monkeypatch, tmp_path, root_ok, state_ok, stub_ok)
    assert _pass(monkeypatch, NOW) == 0
    assert _pass(monkeypatch, NOW + 120.0) == 0
    done = json.loads(gw_ok.read_text(encoding="utf-8"))
    assert len([d for d in done["dms"] if d["to"] == "peer-cell"]) == 1
    assert len([d for d in done["dms"] if d["to"] == "drop-on-meta-edge"]) == 1
    assert len([n for n in done["notes"] if n["to"] == "peer-cell"]) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_unstored_failed_ask_does_not_block_fallback_mint(tmp_path, monkeypatch):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [], "next_id": 1, "ask_rc": 1, "ask_store": False,
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    _watch_env(monkeypatch, tmp_path, root, state_path, stub)
    assert _pass(monkeypatch, NOW) == 1
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert gw["obligations"] == []
    assert len([c for c in gw["calls"] if c[:4] == ["board", "cards", "ask", "729"]]) == 1
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["lab-ovh"].get("mint_attempted_at") is not None

    gw["ask_store"] = True
    gw["ask_rc"] = 0
    gw["list_override"] = {"rc": 1, "stdout": "", "stderr": "listing down"}
    gw_path.write_text(json.dumps(gw), encoding="utf-8")
    for i in range(MAX_CONSECUTIVE_LIST_FAILURES):
        assert _pass(monkeypatch, NOW + (i + 1) * 120.0) == 1
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert gw["obligations"] == []

    assert _pass(monkeypatch, NOW + (MAX_CONSECUTIVE_LIST_FAILURES + 1) * 120.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1
    assert len([c for c in gw["calls"] if c[:4] == ["board", "cards", "ask", "729"]]) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_overlapping_passes_mint_one_row(tmp_path):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({
        "obligations": [],
        "next_id": 1,
        "ask_markers": True,
        "list_barrier": 2,
        "list_barrier_timeout": 2,
        "stamp_created_at": True,
    }), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    env = _base_env(tmp_path, root, state_path, stub, NOW)
    cmd = [sys.executable, "-m", "swarph_cli.scripts.wake_watchdog", *_ARGV]
    procs = [
        subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(2)
    ]
    for proc in procs:
        _out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
    assert len(list(tmp_path.glob("ask-marker-*"))) == 1
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len(gw["obligations"]) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_non_numeric_state_field_is_reset_and_the_pass_continues(tmp_path, monkeypatch, capsys):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _cell(root, "peer-cell", alive=False)
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {
            "missing_since": "not-a-time",
            "alerted_at": "yesterday",
            "mint_attempted_at": ["bad"],
            "list_failures": "nope",
        },
        "peer-cell": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({"obligations": [], "dm_rc": 0, "say_rc": 0}), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    _watch_env(monkeypatch, tmp_path, root, state_path, stub)
    assert _pass(monkeypatch, NOW) == 0
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "resetting non-numeric missing_since" in err
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert isinstance(saved["lab-ovh"]["missing_since"], (int, float))
    assert saved["lab-ovh"]["alerted_at"] is None
    assert saved["lab-ovh"]["mint_attempted_at"] is None
    assert saved["lab-ovh"]["list_failures"] == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert any(d["to"] == "peer-cell" for d in gw["dms"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_peer_attempts_reset_after_recovery(tmp_path, monkeypatch):
    root = tmp_path / "state"
    _cell(root, "peer-cell", alive=False)
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "peer-cell": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({"obligations": [], "dm_rc": 0, "say_rc": 0}), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    _watch_env(monkeypatch, tmp_path, root, state_path, stub)
    assert _pass(monkeypatch, NOW) == 0
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert "peer_attempts" in saved["peer-cell"]
    cursor = root / "peer-cell" / "mesh-sidecar" / "wait_cursor.json"
    cursor.write_text("{}", encoding="utf-8")
    assert _pass(monkeypatch, NOW + 10.0) == 0
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert "peer_attempts" not in saved["peer-cell"]
    assert saved["peer-cell"]["outage"] is False
    cursor.unlink()
    assert _pass(monkeypatch, NOW + 20.0) == 0
    assert _pass(monkeypatch, NOW + 20.0 + wake_watchdog.GAP_SECONDS + 1.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len([d for d in gw["dms"] if d["to"] == "peer-cell"]) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_peer_attempts_expire_after_realert_seconds(tmp_path, monkeypatch):
    root = tmp_path / "state"
    _cell(root, "peer-cell", alive=False)
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "peer-cell": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({"obligations": [], "dm_rc": 0, "say_rc": 0}), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    _watch_env(monkeypatch, tmp_path, root, state_path, stub)
    assert _pass(monkeypatch, NOW) == 0
    assert _pass(monkeypatch, NOW + 120.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len([d for d in gw["dms"] if d["to"] == "peer-cell"]) == 1
    assert _pass(monkeypatch, NOW + REALERT_SECONDS + 5.0) == 0
    gw = json.loads(gw_path.read_text(encoding="utf-8"))
    assert len([d for d in gw["dms"] if d["to"] == "peer-cell"]) == 2
    assert len([d for d in gw["dms"] if d["to"] == "drop-on-meta-edge"]) == 2
    assert len([n for n in gw["notes"] if n["to"] == "peer-cell"]) == 2

    root_f = tmp_path / "fail-state"
    _cell(root_f, "peer-cell", alive=False)
    state_f = tmp_path / "fail-wake.json"
    state_f.write_text(json.dumps({
        "peer-cell": {"missing_since": NOW - 120.0},
    }), encoding="utf-8")
    gw_f = tmp_path / "fail-gw.json"
    gw_f.write_text(json.dumps({"obligations": [], "dm_rc": 1, "say_rc": 1}), encoding="utf-8")
    stub_f = _fake_swarph(tmp_path, gw_f)
    _watch_env(monkeypatch, tmp_path, root_f, state_f, stub_f)
    for i in range(3):
        assert _pass(monkeypatch, NOW + i * 120.0) == 1
    assert _pass(monkeypatch, NOW + 3 * 120.0) == 0
    mid = json.loads(gw_f.read_text(encoding="utf-8"))
    assert len([d for d in mid["dms"] if d["to"] == "peer-cell"]) == 3
    _pass(monkeypatch, NOW + 2 * 120.0 + REALERT_SECONDS + 1.0)
    later = json.loads(gw_f.read_text(encoding="utf-8"))
    assert len([d for d in later["dms"] if d["to"] == "peer-cell"]) == 4


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX swarph stub")
def test_list_failures_resets_on_a_successful_listing(tmp_path, monkeypatch):
    root = tmp_path / "state"
    _cell(root, "lab-ovh", alive=False)
    _yaml(tmp_path / "config")
    state_path = tmp_path / "wake.json"
    state_path.write_text(json.dumps({
        "lab-ovh": {"missing_since": NOW - 120.0, "list_failures": 11},
    }), encoding="utf-8")
    gw_path = tmp_path / "gateway.json"
    gw_path.write_text(json.dumps({"obligations": [], "next_id": 1}), encoding="utf-8")
    stub = _fake_swarph(tmp_path, gw_path)
    _watch_env(monkeypatch, tmp_path, root, state_path, stub)
    assert _pass(monkeypatch, NOW) == 0
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["lab-ovh"]["list_failures"] == 0
