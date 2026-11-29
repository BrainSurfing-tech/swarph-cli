"""Tests for card #1812: Antigravity Stop hook keeping `swarph mesh wait --once` armed."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Iterator

import pytest

from swarph_cli.commands import install_wake_hook as iwh
from swarph_cli.commands import wake_hook_output as who


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("SWARPH_STATE", str(tmp_path / "swarph_state"))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.delenv("SWARPH_DISABLE_WAIT_STOP_HOOK", raising=False)
    yield tmp_path


def _make_sidecar(
    base: Path,
    cell: str = "demo-cell",
    *,
    fresh_inbox: bool = True,
    stale: bool = False,
    monitor_pid_status: str | None = None,
) -> Path:
    side = base / "swarph_state" / cell / "mesh-sidecar"
    side.mkdir(parents=True, exist_ok=True)
    if fresh_inbox:
        inbox = side / "inbox.log"
        inbox.write_text("line\n", encoding="utf-8")
        if stale:
            old = time.time() - 600.0
            os.utime(inbox, (old, old))
    if monitor_pid_status is not None:
        (side / "monitor.pid").write_text(json.dumps({"pid": 999999}), encoding="utf-8")
    return side


def _run_stop(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    payload: Any = None,
    cell: str | None = "demo-cell",
    harness: str = "antigravity",
    extra_argv: list[str] | None = None,
    wait_running: bool = False,
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr(who, "_read_stdin_payload", lambda: payload if payload is not None else {})
    monkeypatch.setattr(
        who,
        "_resolve_cell",
        lambda explicit=None: (cell, "install-time --cell" if cell else "unresolved"),
    )
    monkeypatch.setattr(who, "_wait_process_running", lambda _cell: wait_running)
    argv = ["--harness", harness, "--event", "stop"]
    if cell is not None:
        argv.extend(["--cell", cell])
    if extra_argv:
        argv.extend(extra_argv)
    rc = who.run_wake_hook_output(argv)
    out = json.loads(capsys.readouterr().out)
    return rc, out


# ---------------------------------------------------------------------------
# wake-hook-output --event stop
# ---------------------------------------------------------------------------


def test_stop_unarmed_fresh_sidecar_continues(isolated_env, monkeypatch, capsys):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop", "executionNum": 1},
    )
    assert rc == 0
    assert out["decision"] == "continue"
    assert "demo-cell" in out["reason"]
    assert "swarph mesh wait --once --as demo-cell --max-wait-s 1500" in out["reason"]


def test_stop_custom_max_wait_s_propagated_and_nonpositive_falls_back(
    isolated_env, monkeypatch, capsys
):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
        extra_argv=["--max-wait-s", "900"],
    )
    assert rc == 0
    assert "--max-wait-s 900" in out["reason"]

    rc2, out2 = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
        extra_argv=["--max-wait-s", "0"],
    )
    assert rc2 == 0
    assert "--max-wait-s 1500" in out2["reason"]


def test_stop_fully_idle_false_or_missing_allows_stop(isolated_env, monkeypatch, capsys):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    for payload in (
        {"fullyIdle": False, "terminationReason": "model_stop"},
        {"terminationReason": "model_stop"},
        {"fullyIdle": "true", "terminationReason": "model_stop"},
    ):
        rc, out = _run_stop(monkeypatch, capsys, payload=payload)
        assert rc == 0
        assert out == {}


@pytest.mark.parametrize("reason", ["error", "max_steps_exceeded", "cancelled"])
def test_stop_non_model_stop_termination_reason_allows_stop(
    isolated_env, monkeypatch, capsys, reason
):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": reason},
    )
    assert rc == 0
    assert out == {}


def test_stop_absent_or_none_termination_reason_continues(
    isolated_env, monkeypatch, capsys
):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    for payload in ({"fullyIdle": True}, {"fullyIdle": True, "terminationReason": None}):
        rc, out = _run_stop(monkeypatch, capsys, payload=payload)
        assert rc == 0
        assert out["decision"] == "continue"


def test_stop_execution_num_anti_loop_cap(isolated_env, monkeypatch, capsys):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    for exec_num in (1, 2, True):
        rc, out = _run_stop(
            monkeypatch,
            capsys,
            payload={
                "fullyIdle": True,
                "terminationReason": "model_stop",
                "executionNum": exec_num,
            },
        )
        assert rc == 0
        assert out["decision"] == "continue"

    for exec_num in (3, 4):
        rc, out = _run_stop(
            monkeypatch,
            capsys,
            payload={
                "fullyIdle": True,
                "terminationReason": "model_stop",
                "executionNum": exec_num,
            },
        )
        assert rc == 0
        assert out == {}


@pytest.mark.parametrize("val", ["1", "true", "YES", "On"])
def test_stop_env_opt_out_allows_stop(isolated_env, monkeypatch, capsys, val):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    monkeypatch.setenv("SWARPH_DISABLE_WAIT_STOP_HOOK", val)
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
    )
    assert rc == 0
    assert out == {}


def test_stop_sentinel_file_opt_out_allows_stop(isolated_env, monkeypatch, capsys):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    sentinel = Path.home() / ".swarph" / "disable-wait-stop-hook"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text("", encoding="utf-8")
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
    )
    assert rc == 0
    assert out == {}


def test_stop_live_wait_process_running_allows_stop(isolated_env, monkeypatch, capsys):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
        wait_running=True,
    )
    assert rc == 0
    assert out == {}


@pytest.mark.parametrize(
    ("argv", "cell", "expected"),
    [
        (["python", "-m", "swarph_cli", "mesh", "wait", "--once", "--as", "demo-cell"], "demo-cell", True),
        (["swarph", "mesh", "wait", "--once", "--as", "demo-cell"], "demo-cell", True),
        (["swarph", "mesh", "wait", "--once", "--as=demo-cell", "--max-wait-s", "1500"], "demo-cell", True),
        (["/home/user/.local/bin/swarph", "mesh", "wait", "--once", "--as=demo-cell"], "demo-cell", True),
        (["/usr/bin/python3", "-m", "swarph_cli", "mesh", "wait", "--once", "--as", "demo-cell"], "demo-cell", True),
        (["/usr/bin/python3", "/usr/local/bin/swarph", "mesh", "wait", "--once", "--as", "demo-cell"], "demo-cell", True),
        (["swarph", "mesh", "wait", "--once", "--as", "other-cell"], "demo-cell", False),
        (["swarph", "mesh", "wait", "--once", "--as=other-cell"], "demo-cell", False),
        (["swarph", "mesh", "wait", "--as", "demo-cell"], "demo-cell", False),
        (["swarph", "mesh", "inbox", "--once", "--as", "demo-cell"], "demo-cell", False),
        (["swarph", "wait", "--once", "--as", "demo-cell"], "demo-cell", False),
        (["python", "-c", "print('hello')"], "demo-cell", False),
        (["python3", "-c", "print('swarph mesh wait --once --as demo-cell')"], "demo-cell", False),
        (["grep", "swarph mesh wait --once --as demo-cell", "/tmp/log"], "demo-cell", False),
        (["/usr/bin/python3", "-m", "swarph_cli_x", "mesh", "wait", "--once", "--as", "demo-cell"], "demo-cell", False),
        ([], "demo-cell", False),
    ],
)
def test_cmdline_matches_wait(argv, cell, expected):
    assert who._cmdline_matches_wait(argv, cell) is expected


def test_wait_process_running_proc_scan_and_ps_fallback(tmp_path, monkeypatch):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    # Self PID must be skipped even if its cmdline looks like a match
    self_dir = proc_root / str(os.getpid())
    self_dir.mkdir()
    (self_dir / "cmdline").write_bytes(b"swarph\x00mesh\x00wait\x00--once\x00--as\x00demo-cell\x00")

    other_dir = proc_root / "424242"
    other_dir.mkdir()
    (other_dir / "cmdline").write_bytes(b"python\x00-m\x00swarph_cli\x00mesh\x00inbox\x00--as\x00demo-cell\x00")

    monkeypatch.setattr(who, "_PROC_ROOT", proc_root)
    assert who._wait_process_running("demo-cell") is False

    live_dir = proc_root / "525252"
    live_dir.mkdir()
    (live_dir / "cmdline").write_bytes(
        b"python\x00-m\x00swarph_cli\x00mesh\x00wait\x00--once\x00--as\x00demo-cell\x00"
    )
    assert who._wait_process_running("demo-cell") is True

    # Non-Linux POSIX fallback when /proc is absent
    monkeypatch.setattr(who, "_PROC_ROOT", tmp_path / "no-such-proc")

    class _PsProc:
        returncode = 0
        stdout = (
            f"  {os.getpid()} swarph mesh wait --once --as demo-cell\n"
            "  91919 python -m swarph_cli mesh wait --once --as=demo-cell\n"
        )

    monkeypatch.setattr(who.subprocess, "run", lambda *a, **k: _PsProc())
    assert who._wait_process_running("demo-cell") is True

    class _PsFail:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(who.subprocess, "run", lambda *a, **k: _PsFail())
    assert who._wait_process_running("demo-cell") is False


def test_stop_sidecar_readiness_cases(isolated_env, monkeypatch, capsys):
    import swarph_cli.commands.mesh as mesh_mod

    # Missing inbox.log -> {}
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=False)
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
    )
    assert rc == 0
    assert out == {}

    # Stale inbox.log with dead monitor.pid -> {}
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True, stale=True)
    monkeypatch.setattr(mesh_mod, "pidfile_status", lambda _p: ("stale", None))
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
    )
    assert rc == 0
    assert out == {}

    # Stale inbox.log with live monitor.pid -> continue
    monkeypatch.setattr(mesh_mod, "pidfile_status", lambda _p: ("live_ours", {"pid": 123}))
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
    )
    assert rc == 0
    assert out["decision"] == "continue"


def test_stop_unresolved_cell_allows_stop(isolated_env, monkeypatch, capsys):
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={"fullyIdle": True, "terminationReason": "model_stop"},
        cell=None,
    )
    assert rc == 0
    assert out == {}


@pytest.mark.parametrize("raw_stdin", ["", "not-json", "[1, 2, 3]", "{}"])
def test_stop_malformed_empty_or_nondict_stdin_allows_stop(
    isolated_env, monkeypatch, capsys, raw_stdin
):
    import io

    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)

    class _FakeStdin(io.StringIO):
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(who.sys, "stdin", _FakeStdin(raw_stdin))
    monkeypatch.setattr(
        who, "_resolve_cell", lambda explicit=None: ("demo-cell", "install-time --cell")
    )
    monkeypatch.setattr(who, "_wait_process_running", lambda _c: False)
    rc = who.run_wake_hook_output(
        ["--harness", "antigravity", "--event", "stop", "--cell", "demo-cell"]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_stop_non_antigravity_harness_fails_open(isolated_env, monkeypatch, capsys):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    for harness in ("claude", "codex", "cursor", "unknown-harness"):
        rc, out = _run_stop(
            monkeypatch,
            capsys,
            harness=harness,
            payload={"fullyIdle": True, "terminationReason": "model_stop"},
        )
        assert rc == 0
        assert out == {}


def test_stop_unexpected_exception_fails_open(isolated_env, monkeypatch, capsys):
    monkeypatch.setattr(who, "_read_stdin_payload", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    rc = who.run_wake_hook_output(
        ["--harness", "antigravity", "--event", "stop", "--cell", "demo-cell"]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_stop_real_agy_1520_no_tool_call_payload_continues(
    isolated_env, monkeypatch, capsys
):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    live_payload = {
        "artifactDirectoryPath": "/tmp/artifacts/conv-123",
        "continuationActive": False,
        "conversationId": "conv-123",
        "cwd": "/tmp/ws",
        "error": "",
        "executionNum": 0,
        "fullyIdle": True,
        "hookEventName": "Stop",
        "lastUserInput": "hello",
        "modelName": "demo-model",
        "terminationReason": "NO_TOOL_CALL",
        "transcriptPath": "/tmp/transcripts/conv-123.jsonl",
        "workspacePaths": ["/tmp/ws"],
    }
    rc, out = _run_stop(monkeypatch, capsys, payload=live_payload)
    assert rc == 0
    assert out["decision"] == "continue"
    assert "demo-cell" in out["reason"]
    assert "swarph mesh wait --once --as demo-cell --max-wait-s 1500" in out["reason"]


@pytest.mark.parametrize("reason", ["NO_TOOL_CALL", "model_stop"])
def test_stop_non_empty_error_allows_stop(isolated_env, monkeypatch, capsys, reason):
    _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    rc, out = _run_stop(
        monkeypatch,
        capsys,
        payload={
            "fullyIdle": True,
            "terminationReason": reason,
            "executionNum": 0,
            "error": "upstream execution error",
        },
    )
    assert rc == 0
    assert out == {}


def test_stop_stale_inbox_with_foreign_monitor_pid_allows_stop(
    isolated_env, monkeypatch, capsys
):
    import swarph_cli.commands.mesh as mesh_mod

    side = _make_sidecar(isolated_env, "demo-cell", fresh_inbox=True)
    inbox = side / "inbox.log"
    old = time.time() - 1000.0
    os.utime(inbox, (old, old))

    (side / "monitor.pid").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "self": "demo-cell",
                "cmdline": [
                    "python3",
                    "-m",
                    "swarph_cli",
                    "monitor",
                    "start",
                    "--as",
                    "demo-cell",
                    "--deliver",
                    "pull",
                ],
                "started_at": old,
            }
        ),
        encoding="utf-8",
    )

    assert mesh_mod.pidfile_status(side / "monitor.pid")[0] == "foreign"
    assert who._sidecar_ready("demo-cell") is False

    for reason in ("model_stop", "NO_TOOL_CALL"):
        rc, out = _run_stop(
            monkeypatch,
            capsys,
            payload={
                "fullyIdle": True,
                "terminationReason": reason,
                "executionNum": 0,
                "error": "",
            },
        )
        assert rc == 0
        assert out == {}


# ---------------------------------------------------------------------------
# install-wake-hook --harness antigravity --wait-stop
# ---------------------------------------------------------------------------


def test_antigravity_config_paths(isolated_env, monkeypatch):
    proj = isolated_env / "workspace"
    proj.mkdir()
    monkeypatch.chdir(proj)
    assert iwh._config_path("antigravity", "project") == proj / ".agents" / "hooks.json"
    assert (
        iwh._config_path("antigravity", "user")
        == Path.home() / ".gemini" / "config" / "hooks.json"
    )


def test_install_antigravity_wait_stop_project_idempotent_and_preserves_existing(
    isolated_env, monkeypatch, capsys
):
    proj = isolated_env / "workspace"
    proj.mkdir()
    monkeypatch.chdir(proj)

    hooks_file = proj / ".agents" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    preexisting = {
        "swarph-wake-hook": {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": "python -m swarph_cli wake-hook-output --harness antigravity --cell demo-cell",
                    "timeout": 10,
                }
            ]
        },
        "retry-agent-execution-error": {
            "Stop": [
                {
                    "type": "command",
                    "command": "./hooks/retry.py",
                    "timeout": 45,
                }
            ]
        },
    }
    hooks_file.write_text(json.dumps(preexisting), encoding="utf-8")

    rc = iwh.run_install_wake_hook(
        ["--harness", "antigravity", "--scope", "project", "--cell", "demo-cell", "--wait-stop"]
    )
    assert rc == 0
    capsys.readouterr()

    written = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert written["swarph-wake-hook"] == preexisting["swarph-wake-hook"]
    assert written["retry-agent-execution-error"] == preexisting["retry-agent-execution-error"]

    stop_entries = written["swarph-mesh-wait-stop"]["Stop"]
    assert len(stop_entries) == 1
    assert stop_entries[0]["type"] == "command"
    assert stop_entries[0]["timeout"] == 10
    assert "--harness antigravity" in stop_entries[0]["command"]
    assert "--event stop" in stop_entries[0]["command"]
    assert "--cell demo-cell" in stop_entries[0]["command"]
    assert "--max-wait-s" not in stop_entries[0]["command"]

    # Second run is idempotent
    rc2 = iwh.run_install_wake_hook(
        ["--harness", "antigravity", "--scope", "project", "--cell", "demo-cell", "--wait-stop"]
    )
    assert rc2 == 0
    assert "no change needed" in capsys.readouterr().err

    # Custom --max-wait-s updates command cleanly
    rc3 = iwh.run_install_wake_hook(
        [
            "--harness",
            "antigravity",
            "--scope",
            "project",
            "--cell",
            "demo-cell",
            "--wait-stop",
            "--max-wait-s",
            "900",
        ]
    )
    assert rc3 == 0
    written3 = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert "--max-wait-s 900" in written3["swarph-mesh-wait-stop"]["Stop"][0]["command"]


def test_install_wait_stop_dry_run_writes_nothing(isolated_env, monkeypatch, capsys):
    proj = isolated_env / "workspace"
    proj.mkdir()
    monkeypatch.chdir(proj)
    rc = iwh.run_install_wake_hook(
        [
            "--harness",
            "antigravity",
            "--scope",
            "project",
            "--cell",
            "demo-cell",
            "--wait-stop",
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "swarph-mesh-wait-stop" in out
    assert not (proj / ".agents").exists()


def test_uninstall_wait_stop_removes_only_owned_and_preserves_foreign(
    isolated_env, monkeypatch, capsys
):
    proj = isolated_env / "workspace"
    proj.mkdir()
    monkeypatch.chdir(proj)
    hooks_file = proj / ".agents" / "hooks.json"

    # Install both swarph-wake-hook and swarph-mesh-wait-stop
    assert (
        iwh.run_install_wake_hook(
            ["--harness", "antigravity", "--scope", "project", "--cell", "demo-cell"]
        )
        == 0
    )
    assert (
        iwh.run_install_wake_hook(
            ["--harness", "antigravity", "--scope", "project", "--cell", "demo-cell", "--wait-stop"]
        )
        == 0
    )
    data = json.loads(hooks_file.read_text(encoding="utf-8"))
    data["foreign-hook"] = {"Stop": [{"type": "command", "command": "./foreign.sh"}]}
    hooks_file.write_text(json.dumps(data), encoding="utf-8")

    rc = iwh.run_install_wake_hook(
        ["--harness", "antigravity", "--scope", "project", "--wait-stop", "--uninstall"]
    )
    assert rc == 0
    after = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert "swarph-mesh-wait-stop" not in after
    assert "swarph-wake-hook" in after
    assert after["foreign-hook"] == data["foreign-hook"]

    # Also test preserving a foreign entry inside swarph-mesh-wait-stop.Stop
    after["swarph-mesh-wait-stop"] = {
        "Stop": [
            {"type": "command", "command": "./custom-stop.sh"},
            iwh._new_wait_stop_entry("demo-cell"),
        ]
    }
    hooks_file.write_text(json.dumps(after), encoding="utf-8")
    rc2 = iwh.run_install_wake_hook(
        ["--harness", "antigravity", "--scope", "project", "--wait-stop", "--uninstall"]
    )
    assert rc2 == 0
    after2 = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert after2["swarph-mesh-wait-stop"]["Stop"] == [
        {"type": "command", "command": "./custom-stop.sh"}
    ]


def test_wait_stop_refuses_non_antigravity_and_user_cell_and_bad_max_wait(
    isolated_env, monkeypatch, capsys
):
    proj = isolated_env / "workspace"
    proj.mkdir()
    monkeypatch.chdir(proj)

    # Non-antigravity harness refused loudly (exit 2)
    rc1 = iwh.run_install_wake_hook(
        ["--harness", "claude", "--scope", "project", "--cell", "demo-cell", "--wait-stop"]
    )
    assert rc1 == 2
    assert "LOUD REFUSAL" in capsys.readouterr().err
    assert not (proj / ".claude" / "settings.json").exists()

    # --wait-stop --cell with --scope user refused loudly (#527)
    rc2 = iwh.run_install_wake_hook(
        ["--harness", "antigravity", "--scope", "user", "--cell", "demo-cell", "--wait-stop"]
    )
    assert rc2 == 2
    assert "LOUD REFUSAL" in capsys.readouterr().err
    assert not (Path.home() / ".gemini" / "config" / "hooks.json").exists()

    # --max-wait-s <= 0 refused loudly (exit 2)
    for bad in ("0", "-10"):
        rc3 = iwh.run_install_wake_hook(
            [
                "--harness",
                "antigravity",
                "--scope",
                "project",
                "--cell",
                "demo-cell",
                "--wait-stop",
                "--max-wait-s",
                bad,
            ]
        )
        assert rc3 == 2
        assert "LOUD REFUSAL" in capsys.readouterr().err
        assert not (proj / ".agents" / "hooks.json").exists()
