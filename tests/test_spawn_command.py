"""Tests for ``swarph spawn`` (Phase 7 / v0.6.0)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator

import pytest
import yaml

from swarph_cli.cell import SCHEMA_VERSION_V1, CellError
from swarph_cli.commands.spawn import (
    _build_claude_argv,
    _build_codex_argv,
    _scrubbed_codex_env,
    _split_passthrough,
    run_spawn,
)
from swarph_cli.cell import load_cell


def _identity_cell(name: str = "cell-under-test"):
    """#360: the env builders now REQUIRE the cell, because the launcher is the
    only layer that knows which cell it is creating. These tests assert the
    BILLING SCRUB, which is unchanged; the cell is threaded through so the
    scrub assertions keep running."""
    import types as _types
    from pathlib import Path as _Path
    return _types.SimpleNamespace(name=name, cwd=_Path("/tmp/cell-under-test"))




@pytest.fixture
def isolated_xdg(tmp_path, monkeypatch) -> Iterator[Path]:
    config_root = tmp_path / "config"
    state_root = tmp_path / "state"
    config_root.mkdir()
    state_root.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_root))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_root))
    yield tmp_path


@pytest.fixture
def fake_cell_yaml(tmp_path):
    """Drop a valid cell.yaml under tmp_path/cell.yaml and return its path."""
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "lab-ovh",
        "role": "lab-test",
        "cwd": str(tmp_path),
        "provider": "claude",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_split_passthrough_no_separator():
    own, passthrough = _split_passthrough(["lab", "--dry-run"])
    assert own == ["lab", "--dry-run"]
    assert passthrough == []


def test_split_passthrough_with_separator():
    own, passthrough = _split_passthrough(
        ["lab", "--", "--resume", "--profile", "x"]
    )
    assert own == ["lab"]
    assert passthrough == ["--resume", "--profile", "x"]


def test_split_passthrough_separator_at_start():
    own, passthrough = _split_passthrough(["--", "--bare"])
    assert own == []
    assert passthrough == ["--bare"]


def test_build_claude_argv_minimal(fake_cell_yaml):
    cell = load_cell(fake_cell_yaml)
    argv = _build_claude_argv(
        cell, "550e8400-e29b-41d4-a716-446655440000", no_starter=False, passthrough=[]
    )
    assert argv == [
        "claude",
        "--name",
        "lab-test",
        "--session-id",
        "550e8400-e29b-41d4-a716-446655440000",
    ]


def test_build_claude_argv_with_starter(fake_cell_yaml, tmp_path):
    starter = tmp_path / "starter.md"
    starter.write_text("you are lab; act AI-to-AI.")
    payload = yaml.safe_load(fake_cell_yaml.read_text())
    payload["starter_prompt_path"] = "starter.md"
    fake_cell_yaml.write_text(yaml.safe_dump(payload))
    cell = load_cell(fake_cell_yaml)

    argv = _build_claude_argv(
        cell, "550e8400-e29b-41d4-a716-446655440000",
        no_starter=False, passthrough=[],
    )
    assert "--append-system-prompt" in argv
    idx = argv.index("--append-system-prompt")
    assert "AI-to-AI" in argv[idx + 1]


def test_build_claude_argv_no_starter_flag_skips_injection(
    fake_cell_yaml, tmp_path
):
    starter = tmp_path / "starter.md"
    starter.write_text("hello")
    payload = yaml.safe_load(fake_cell_yaml.read_text())
    payload["starter_prompt_path"] = "starter.md"
    fake_cell_yaml.write_text(yaml.safe_dump(payload))
    cell = load_cell(fake_cell_yaml)

    argv = _build_claude_argv(
        cell, "550e8400-e29b-41d4-a716-446655440000",
        no_starter=True, passthrough=[],
    )
    assert "--append-system-prompt" not in argv


def test_build_claude_argv_passthrough_appended_in_order(fake_cell_yaml):
    cell = load_cell(fake_cell_yaml)
    argv = _build_claude_argv(
        cell, "550e8400-e29b-41d4-a716-446655440000",
        no_starter=False, passthrough=["--resume", "--profile", "x"],
    )
    assert argv[-3:] == ["--resume", "--profile", "x"]


def test_build_codex_argv_default_sandbox(tmp_path):
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)

    argv = _build_codex_argv(cell, passthrough=[])
    assert argv == [
        "codex",
        "-C",
        ".",          # #314: relative, NOT str(tmp_path) — CodexMembrane.launch chdirs
        "-s",
        "workspace-write",
        "-a",
        "on-request",
    ]
    # The point of `.` is that NOTHING path-shaped crosses the exec boundary, where
    # Windows re-splits on spaces. Assert the property, not just the spelling — a
    # future edit that reintroduces an absolute path fails HERE even if it keeps -C.
    assert str(tmp_path) not in argv
    assert "--append-system-prompt" not in argv
    assert "--session-id" not in argv
    assert "--resume" not in argv


def test_build_codex_argv_explicit_sandbox_and_passthrough(tmp_path):
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
        "sandbox": "read-only",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)

    argv = _build_codex_argv(cell, passthrough=["--model", "gpt-5"])
    assert argv == [
        "codex",
        "-C",
        ".",          # #314: relative — CodexMembrane.launch chdirs
        "-s",
        "read-only",
        "-a",
        "on-request",
        "--model",
        "gpt-5",
    ]


def test_build_codex_argv_rejects_unknown_sandbox(tmp_path):
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
        "sandbox": "danger-full-access",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)

    with pytest.raises(CellError, match="sandbox"):
        _build_codex_argv(cell, passthrough=[])


@pytest.fixture
def codex_cell_yaml(fake_cell_yaml):
    def write(**options):
        payload = yaml.safe_load(fake_cell_yaml.read_text(encoding="utf-8"))
        payload.update(provider="codex", **options)
        fake_cell_yaml.write_text(yaml.safe_dump(payload), encoding="utf-8")
        return fake_cell_yaml
    return write


@pytest.mark.parametrize("sid", [None, "uuid-x"], ids=["fresh", "resume"])
@pytest.mark.parametrize(("settings", "flags"), [
    ({}, []),
    ({"approvals_reviewer": "auto_review"}, ["-c", 'approvals_reviewer="auto_review"']),
    ({"approvals_reviewer": "user"}, ["-c", 'approvals_reviewer="user"']),
    ({"codex_profile": "gpt-lc"}, ["--profile", "gpt-lc"]),
])
def test_codex_cell_flags(sid, settings, flags, codex_cell_yaml, monkeypatch):
    from swarph_cli.commands import spawn

    monkeypatch.setattr(spawn, "_newest_codex_session_for_cwd", lambda cwd: sid)
    cell = load_cell(codex_cell_yaml(**settings))
    prefix = ["codex", "resume", sid] if sid else ["codex"]
    assert _build_codex_argv(cell, ["--model", "gpt-5"]) == [
        *prefix, "-C", ".", "-s", "workspace-write", "-a", "on-request",
        *flags, "--model", "gpt-5",
    ]


@pytest.mark.parametrize("sid", [None, "uuid-x"], ids=["fresh", "resume"])
@pytest.mark.parametrize("policy", ["on-request", "never"])
def test_codex_cell_approval_policy(sid, policy, codex_cell_yaml, monkeypatch):
    """The cell's approval_policy replaces the default -a value, once, on both paths.

    codex refuses a second -a, so passing `-- -a never` through cannot work:
    the policy has to come from cell.yaml or not at all.
    """
    from swarph_cli.commands import spawn

    monkeypatch.setattr(spawn, "_newest_codex_session_for_cwd", lambda cwd: sid)
    cell = load_cell(codex_cell_yaml(approval_policy=policy))
    argv = _build_codex_argv(cell, [])
    prefix = ["codex", "resume", sid] if sid else ["codex"]
    assert argv == [*prefix, "-C", ".", "-s", "workspace-write", "-a", policy]
    assert argv.count("-a") == 1


@pytest.mark.parametrize(("key", "invalid", "allowed"), [
    ("approval_policy", "untrusted", "on-request or never"),
    ("approval_policy", "on-failure", "on-request or never"),
    ("approval_policy", "Never", "on-request or never"),
    ("approval_policy", "", "on-request or never"),
    ("approval_policy", None, "on-request or never"),
    ("approval_policy", False, "on-request or never"),
    ("approval_policy", ["never"], "on-request or never"),
    ("approvals_reviewer", "never", "auto_review or user"),
    ("approvals_reviewer", None, "auto_review or user"),
    ("approvals_reviewer", ["auto_review"], "auto_review or user"),
    ("codex_profile", None, "plain identifier"),
    ("codex_profile", 7, "plain identifier"),
    ("codex_profile", "", "plain identifier"),
    ("codex_profile", "--help", "plain identifier"),
    ("codex_profile", "../other", "plain identifier"),
    ("codex_profile", "two words", "plain identifier"),
    ("codex_profile", r"some\profile", "plain identifier"),
    ("codex_profile", 'a"b', "plain identifier"),
])
def test_spawn_refuses_invalid_codex_cell_flags(key, invalid, allowed, codex_cell_yaml, capsys):
    result = run_spawn([str(codex_cell_yaml(**{key: invalid})), "--dry-run"])
    captured = capsys.readouterr()
    assert result == 1
    assert key in captured.err and allowed in captured.err
    assert not captured.out


@pytest.mark.parametrize("mode", ["dry-run", "launch"])
@pytest.mark.parametrize("settings", [
    {"approvals_reviewer": "auto_review"},
    {"codex_profile": "gpt-lc"},
    {"approvals_reviewer": "auto_review", "codex_profile": "gpt-lc"},
    {"approval_policy": "never"},
])
def test_spawn_refuses_codex_keys_on_claude(
    mode, settings, fake_cell_yaml, isolated_xdg, monkeypatch, capsys,
):
    from swarph_cli.commands import spawn

    payload = yaml.safe_load(fake_cell_yaml.read_text(encoding="utf-8"))
    payload.update(settings)
    fake_cell_yaml.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setattr(spawn.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(
        spawn, "_launch_via_tmux",
        lambda *args: pytest.fail("Reached tmux with Codex keys on a Claude cell"),
    )
    argv = [str(fake_cell_yaml), "--no-banner"]
    if mode == "dry-run":
        argv.append("--dry-run")
    assert run_spawn(argv) == 1
    captured = capsys.readouterr()
    assert "apply only to provider codex" in captured.err
    assert all(key in captured.err for key in settings)
    assert not captured.out


@pytest.mark.parametrize("sid", [None, "uuid-x"], ids=["fresh", "resume"])
def test_windows_codex_launch_keeps_cell_flag_boundaries(
    sid, codex_cell_yaml, monkeypatch, tmp_path,
):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from swarph_cli.commands import spawn

    monkeypatch.setattr(spawn, "_newest_codex_session_for_cwd", lambda cwd: sid)
    cell = load_cell(codex_cell_yaml(approvals_reviewer="auto_review", codex_profile="gpt-lc"))
    argv = spawn._build_codex_argv(cell, [])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(spawn.sys, "platform", "win32")
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(spawn.subprocess, "run", run)
    binary = "C:/Program Files/Codex/codex.exe"

    assert spawn.MEMBRANES["codex"].launch(cell, binary, argv) == 0
    run.assert_called_once()
    prefix = [binary, "resume", sid] if sid else [binary]
    assert run.call_args.args[0] == [
        *prefix, "-C", ".", "-s", "workspace-write", "-a", "on-request",
        "-c", 'approvals_reviewer="auto_review"', "--profile", "gpt-lc",
    ]


def test_scrubbed_codex_env_drops_openai_billing_keys(monkeypatch):
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
    ):
        monkeypatch.setenv(key, f"leak-{key}")
    monkeypatch.setenv("KEEP_ME", "ok")

    env = _scrubbed_codex_env(_identity_cell())
    assert "KEEP_ME" in env
    assert env["SWARPH_SPAWN"] == "1"
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
    ):
        assert key not in env


# ---------------------------------------------------------------------------
# run_spawn — argparse + dispatch (without exec)
# ---------------------------------------------------------------------------


def test_run_spawn_no_args_prints_usage(isolated_xdg, capsys, monkeypatch):
    monkeypatch.chdir(isolated_xdg)  # no ./cell.yaml here
    rc = run_spawn(argv=[])
    captured = capsys.readouterr()
    # #319: usage-on-empty is a REFUSAL — nothing was spawned, and a 0 told
    # `set -e` and CI that something was. 2, init's refusal convention.
    assert rc == 2
    assert "swarph spawn" in captured.err.lower()


def test_run_spawn_dry_run_explicit_path(
    isolated_xdg, fake_cell_yaml, capsys
):
    rc = run_spawn(argv=[str(fake_cell_yaml), "--dry-run"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "dry-run" in captured.err
    assert "lab-test" in captured.err
    assert captured.out.startswith("claude --name lab-test")


def test_run_spawn_dry_run_via_onboarding_flag(
    isolated_xdg, fake_cell_yaml, capsys
):
    rc = run_spawn(argv=["--onboarding", str(fake_cell_yaml), "--dry-run"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "lab-test" in captured.err


def test_run_spawn_mesh_gateway_url_returns_not_implemented(
    isolated_xdg, capsys
):
    rc = run_spawn(
        argv=[
            "--onboarding",
            "mesh-gateway://peers/x/spawn-context",
            "--dry-run",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "v0.7" in captured.err


def test_run_spawn_print_id_emits_uuid_to_stdout(
    isolated_xdg, fake_cell_yaml, capsys
):
    rc = run_spawn(
        argv=[str(fake_cell_yaml), "--dry-run", "--print-id"]
    )
    captured = capsys.readouterr()
    assert rc == 0
    # First line of stdout is the UUID, second is the dry-run command.
    first_line = captured.out.splitlines()[0]
    import uuid as _uuid
    _uuid.UUID(first_line)


def test_run_spawn_invalid_cell_returns_1(isolated_xdg, capsys):
    rc = run_spawn(argv=["/no/such/file.yaml"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "not found" in captured.err


def test_run_spawn_persists_session_id_across_invocations(
    isolated_xdg, fake_cell_yaml, capsys
):
    """R5 invariant — same role re-spawned reuses the same session-id."""
    run_spawn(argv=[str(fake_cell_yaml), "--dry-run", "--print-id"])
    out1 = capsys.readouterr().out.splitlines()[0]
    run_spawn(argv=[str(fake_cell_yaml), "--dry-run", "--print-id"])
    out2 = capsys.readouterr().out.splitlines()[0]
    assert out1 == out2


def test_run_spawn_passthrough_args_after_double_dash(
    isolated_xdg, fake_cell_yaml, capsys
):
    rc = run_spawn(
        argv=[str(fake_cell_yaml), "--dry-run", "--", "--resume"]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "--resume" in captured.out


def test_run_spawn_codex_dry_run_prints_fresh_session_note(
    isolated_xdg, tmp_path, capsys
):
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
        "session_id": "550e8400-e29b-41d4-a716-446655440000",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")

    rc = run_spawn(argv=[str(p), "--dry-run", "--print-id"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out.splitlines()[0] == "codex: fresh-session-per-spawn, no pinned id"
    # #314: argv carries `.`, not the absolute cwd (CodexMembrane.launch chdirs).
    assert captured.out.splitlines()[1].startswith("codex -C .")
    assert str(tmp_path) not in captured.out          # no abs path crosses to stdout
    # ...and the operator is told stdout is not runnable from anywhere:
    assert f"cwd:         {tmp_path}" in captured.err
    assert "argv paths are RELATIVE" in captured.err
    assert "-s workspace-write" in captured.out
    assert "-a on-request" in captured.out
    assert "--append-system-prompt" not in captured.out
    assert "session_id:  codex: fresh-session-per-spawn" in captured.err
    assert "cell.yaml session_id ignored" in captured.err


def test_run_spawn_codex_launch_scrubs_env(
    isolated_xdg, tmp_path, monkeypatch
):
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
        "sandbox": "read-only",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")

    captured = {}
    monkeypatch.setattr(
        "shutil.which",
        lambda name: "/usr/bin/codex" if name == "codex" else None,
    )

    def fake_execve(path, argv, env):
        captured["path"] = path
        captured["argv"] = argv
        captured["env"] = env

    class _RunResult:
        returncode = 0

    def fake_run(argv, env, **_kwargs):
        captured["path"] = argv[0]
        captured["argv"] = ["codex", *argv[1:]]
        captured["env"] = env
        return _RunResult()

    monkeypatch.setattr("os.execve", fake_execve)
    monkeypatch.setattr("subprocess.run", fake_run)
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
    ):
        monkeypatch.setenv(key, f"leak-{key}")

    rc = run_spawn(argv=[str(p), "--no-banner"])
    assert rc == 0
    assert captured["path"] == "/usr/bin/codex"
    assert captured["argv"] == [
        "codex",
        "-C",
        ".",          # #314: relative — CodexMembrane.launch chdirs
        "-s",
        "read-only",
        "-a",
        "on-request",
    ]
    assert captured["env"]["SWARPH_SPAWN"] == "1"
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "CODEX_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
    ):
        assert key not in captured["env"]


def test_run_spawn_codex_missing_binary_returns_127(
    isolated_xdg, tmp_path, monkeypatch, capsys
):
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: None)

    rc = run_spawn(argv=[str(p), "--no-banner"])
    captured = capsys.readouterr()
    assert rc == 127
    assert "'codex' binary not found" in captured.err


def test_run_spawn_auto_discovers_cwd_cell_yaml(
    isolated_xdg, fake_cell_yaml, monkeypatch, capsys
):
    monkeypatch.chdir(fake_cell_yaml.parent)
    rc = run_spawn(argv=["--dry-run"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "lab-test" in captured.err


def test_run_spawn_new_instance_no_base_falls_through(
    isolated_xdg, fake_cell_yaml, capsys
):
    """v0.7 PR-B — `--new-instance` with NO base sidecar lands in the
    base slot (degenerate-case fallthrough) AND surfaces a stderr note
    explaining the operator should spawn the original first."""
    from swarph_cli.cell import session_state_path

    rc = run_spawn(argv=[str(fake_cell_yaml), "--dry-run", "--print-id", "--new-instance"])
    captured = capsys.readouterr()
    assert rc == 0

    # Sidecar IS written to base slot (degenerate case fallthrough)
    base_sidecar = session_state_path("lab-test")
    assert base_sidecar.exists()
    # Sibling slot NOT written (no sibling created)
    sibling_sidecar = session_state_path("lab-test-2")
    assert not sibling_sidecar.exists()
    # Stderr surfaces the degenerate-case note
    assert "no existing sidecar" in captured.err
    assert "FIRST instance" in captured.err


def test_run_spawn_new_instance_with_base_mints_sibling_slot(
    isolated_xdg, fake_cell_yaml, capsys
):
    """v0.7 PR-B — `--new-instance` with base sidecar present allocates
    slot 2 AND persists. Sibling resumable via `swarph spawn <role>-2`."""
    from swarph_cli.cell import session_state_path, _read_session_sidecar

    # First spawn establishes base slot
    run_spawn(argv=[str(fake_cell_yaml), "--dry-run", "--print-id"])
    base_uuid = capsys.readouterr().out.splitlines()[0]

    # Second spawn with --new-instance allocates slot 2
    rc = run_spawn(argv=[str(fake_cell_yaml), "--dry-run", "--print-id", "--new-instance"])
    captured = capsys.readouterr()
    assert rc == 0
    sibling_uuid = captured.out.splitlines()[0]
    assert sibling_uuid != base_uuid

    base_sidecar = session_state_path("lab-test")
    sibling_sidecar = session_state_path("lab-test-2")
    assert _read_session_sidecar(base_sidecar)[0] == base_uuid
    assert _read_session_sidecar(sibling_sidecar)[0] == sibling_uuid

    # Dry-run output shows the sibling slot label
    assert "lab-test-2" in captured.err
    assert "sibling slot" in captured.err
    # claude --name uses slot-suffixed role
    assert "claude --name lab-test-2" in captured.out


def test_run_spawn_new_instance_warns_when_cell_yaml_pins_session_id(
    isolated_xdg, fake_cell_yaml, capsys
):
    """v0.7 PR-A — pinned cell.yaml session_id wins over --new-instance;
    surface the conflict as a stderr warning."""
    fixed = "550e8400-e29b-41d4-a716-446655440000"
    payload = yaml.safe_load(fake_cell_yaml.read_text())
    payload["session_id"] = fixed
    fake_cell_yaml.write_text(yaml.safe_dump(payload))

    rc = run_spawn(argv=[str(fake_cell_yaml), "--dry-run", "--print-id", "--new-instance"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out.splitlines()[0] == fixed  # pinned UUID wins
    assert "--new-instance ignored" in captured.err
    assert "cell.yaml pins session_id" in captured.err


def test_run_spawn_resume_sibling_via_slot_role(
    isolated_xdg, fake_cell_yaml, capsys
):
    """v0.7 PR-B — `swarph spawn <role>-2` resumes the sibling created
    via prior `--new-instance`, using base cell.yaml for cell-context."""
    from swarph_cli.cell import cells_dir
    # Place cell.yaml under XDG cells dir so role-name resolution works
    base_yaml = cells_dir() / "lab-test.yaml"
    base_yaml.parent.mkdir(parents=True, exist_ok=True)
    base_yaml.write_text(fake_cell_yaml.read_text())

    # 1) Spawn base
    run_spawn(argv=["lab-test", "--dry-run", "--print-id"])
    base_uuid = capsys.readouterr().out.splitlines()[0]
    # 2) Spawn sibling slot 2
    run_spawn(argv=["lab-test", "--dry-run", "--print-id", "--new-instance"])
    sibling_uuid = capsys.readouterr().out.splitlines()[0]
    # 3) Resume sibling via slot-role
    rc = run_spawn(argv=["lab-test-2", "--dry-run", "--print-id"])
    captured = capsys.readouterr()
    assert rc == 0
    resumed_uuid = captured.out.splitlines()[0]
    assert resumed_uuid == sibling_uuid  # same UUID; sidecar resume worked
    assert "claude --name lab-test-2" in captured.out  # display uses slot-role


def test_run_spawn_dry_run_redacts_starter_prompt_in_command(
    isolated_xdg, fake_cell_yaml, capsys
):
    starter = fake_cell_yaml.parent / "starter.md"
    starter.write_text(
        "this is a long starter prompt that should be redacted in dry-run output"
    )
    payload = yaml.safe_load(fake_cell_yaml.read_text())
    payload["starter_prompt_path"] = "starter.md"
    fake_cell_yaml.write_text(yaml.safe_dump(payload))

    rc = run_spawn(argv=[str(fake_cell_yaml), "--dry-run"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "redacted" not in captured.out  # the literal word from the prompt
    assert "starter prompt>" in captured.out  # the redaction marker


# ---------------------------------------------------------------------------
# v0.7.5 — _session_state_exists + --resume on existing session
# ---------------------------------------------------------------------------
#
# Closes the bug surfaced 2026-05-14 post-reboot: claude --session-id <UUID>
# rejects with "Session ID <UUID> is already in use" when on-disk session
# state exists, even after host reboot (files persist; check is filesystem-
# based not runtime-lock-based). Fix: detect existing state + switch from
# --session-id (create-new semantic) to --resume (attach-existing semantic).


def test_session_state_exists_false_for_fresh_uuid(tmp_path, monkeypatch):
    """No filesystem state for the UUID = fresh; _build_claude_argv uses
    --session-id (create-new semantic)."""
    from swarph_cli.commands.spawn import _session_state_exists

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    fresh_uuid = "00000000-0000-0000-0000-000000000000"
    assert _session_state_exists(fresh_uuid) is False


def test_session_state_exists_true_when_file_history_present(tmp_path, monkeypatch):
    """File-history dir alone is enough to flip detection (any one of the
    three location signals triggers)."""
    from swarph_cli.commands.spawn import _session_state_exists

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    uuid = "a30e406c-8bae-4ea2-8cb2-fb0dff35a6f0"
    (tmp_path / ".claude" / "file-history" / uuid).mkdir(parents=True)
    assert _session_state_exists(uuid) is True


def test_session_state_exists_true_when_session_env_present(tmp_path, monkeypatch):
    from swarph_cli.commands.spawn import _session_state_exists

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    uuid = "a30e406c-8bae-4ea2-8cb2-fb0dff35a6f0"
    (tmp_path / ".claude" / "session-env").mkdir(parents=True)
    (tmp_path / ".claude" / "session-env" / uuid).write_text("")
    assert _session_state_exists(uuid) is True


def test_session_state_exists_true_when_project_jsonl_present(tmp_path, monkeypatch):
    """Projects path varies by project-hash; glob discovers any match."""
    from swarph_cli.commands.spawn import _session_state_exists

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    uuid = "a30e406c-8bae-4ea2-8cb2-fb0dff35a6f0"
    proj = tmp_path / ".claude" / "projects" / "-some-project-hash"
    proj.mkdir(parents=True)
    (proj / f"{uuid}.jsonl").write_text("{}\n")
    assert _session_state_exists(uuid) is True


def test_build_claude_argv_uses_session_id_when_fresh(fake_cell_yaml, tmp_path, monkeypatch):
    """No prior session state → --session-id (create-new) verb."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    cell = load_cell(fake_cell_yaml)
    argv = _build_claude_argv(
        cell=cell,
        session_id="00000000-0000-0000-0000-000000000000",
        no_starter=True,
        passthrough=[],
    )
    assert "--session-id" in argv
    assert "--resume" not in argv


def test_build_claude_argv_uses_resume_when_state_exists(fake_cell_yaml, tmp_path, monkeypatch):
    """Prior session state exists → --resume (attach-existing) verb.

    Closes the v0.7.4 spawn-after-reboot rejection class.
    """
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    uuid = "a30e406c-8bae-4ea2-8cb2-fb0dff35a6f0"
    (tmp_path / ".claude" / "file-history" / uuid).mkdir(parents=True)
    cell = load_cell(fake_cell_yaml)
    argv = _build_claude_argv(
        cell=cell,
        session_id=uuid,
        no_starter=True,
        passthrough=[],
    )
    assert "--resume" in argv
    assert "--session-id" not in argv
    # UUID still passed (just as --resume's value not --session-id's)
    assert uuid in argv


# ---------------------------------------------------------------------------
# Phase 1B v0 — cell.yaml routing field (2026-05-19)
# ---------------------------------------------------------------------------


def test_validate_routing_absent_allows(fake_cell_yaml):
    """No `routing` field → default Anthropic, _validate_routing returns silently."""
    from swarph_cli.commands.spawn import _validate_routing
    cell = load_cell(fake_cell_yaml)
    # fake_cell_yaml has no routing field → should pass
    _validate_routing(cell)  # no exception = pass


def test_validate_routing_explicit_anthropic_allows(tmp_path):
    """`routing.native: anthropic` → allowed (explicit form)."""
    from swarph_cli.commands.spawn import _validate_routing
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "lab-ovh",
        "role": "lab-test",
        "cwd": str(tmp_path),
        "provider": "claude",
        "routing": {"native": "anthropic"},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    _validate_routing(cell)  # no exception = pass


def test_validate_routing_non_anthropic_rejects(tmp_path):
    """`routing.native: openrouter` → rejected for claude provider."""
    from swarph_cli.commands.spawn import _validate_routing
    from swarph_cli.cell import CellError
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "lab-ovh",
        "role": "lab-test",
        "cwd": str(tmp_path),
        "provider": "claude",
        "routing": {"native": "openrouter"},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    with pytest.raises(CellError) as exc_info:
        _validate_routing(cell)
    err = str(exc_info.value)
    assert "openrouter" in err
    assert "claude" in err
    assert "anthropic" in err


def test_validate_routing_non_dict_rejects(tmp_path):
    """`routing: "anthropic"` (string instead of dict) → schema error."""
    from swarph_cli.commands.spawn import _validate_routing
    from swarph_cli.cell import CellError
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "lab-ovh",
        "role": "lab-test",
        "cwd": str(tmp_path),
        "provider": "claude",
        "routing": "anthropic",  # WRONG — should be dict
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    with pytest.raises(CellError) as exc_info:
        _validate_routing(cell)
    assert "mapping" in str(exc_info.value)


def test_validate_routing_omitted_native_allows(tmp_path):
    """`routing: {}` (empty dict, no native key) → defaults to anthropic, allows."""
    from swarph_cli.commands.spawn import _validate_routing
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "lab-ovh",
        "role": "lab-test",
        "cwd": str(tmp_path),
        "provider": "claude",
        "routing": {},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    _validate_routing(cell)  # default anthropic = allowed


def test_run_spawn_rejects_non_anthropic_routing_in_dry_run(
    fake_cell_yaml, isolated_xdg, capsys
):
    """End-to-end: `swarph spawn --dry-run` with non-anthropic routing → exit 1 + error message."""
    payload = yaml.safe_load(fake_cell_yaml.read_text())
    payload["routing"] = {"native": "gemini"}
    fake_cell_yaml.write_text(yaml.safe_dump(payload))
    rc = run_spawn(["--dry-run", str(fake_cell_yaml)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "gemini" in captured.err
    assert "claude" in captured.err
    assert "anthropic" in captured.err


def test_validate_routing_codex_absent_allows(tmp_path):
    from swarph_cli.commands.spawn import _validate_routing
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    _validate_routing(cell)


def test_validate_routing_codex_native_allows(tmp_path):
    from swarph_cli.commands.spawn import _validate_routing
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
        "routing": {"native": "codex"},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    _validate_routing(cell)


def test_validate_routing_codex_rejects_openai_alias(tmp_path):
    from swarph_cli.commands.spawn import _validate_routing
    from swarph_cli.cell import CellError
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gpt-ops",
        "role": "gpt-ops",
        "cwd": str(tmp_path),
        "provider": "codex",
        "routing": {"native": "openai"},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    with pytest.raises(CellError) as exc_info:
        _validate_routing(cell)
    err = str(exc_info.value)
    assert "openai" in err
    assert "codex" in err


# ---------------------------------------------------------------------------
# Antigravity Spawn Tests
# ---------------------------------------------------------------------------


def test_validate_routing_antigravity_allows(tmp_path):
    """`routing.native: antigravity` or `gemini` → allowed for antigravity provider."""
    from swarph_cli.commands.spawn import _validate_routing
    for native in ("antigravity", "gemini"):
        payload = {
            "schema_version": SCHEMA_VERSION_V1,
            "name": "gemini-researcher",
            "role": "gemini-researcher",
            "cwd": str(tmp_path),
            "provider": "antigravity",
            "routing": {"native": native},
        }
        p = tmp_path / f"cell_{native}.yaml"
        p.write_text(yaml.safe_dump(payload), encoding="utf-8")
        cell = load_cell(p)
        _validate_routing(cell)  # passes silently


def test_validate_routing_antigravity_rejects_anthropic(tmp_path):
    """`routing.native: anthropic` → rejected for antigravity provider."""
    from swarph_cli.commands.spawn import _validate_routing
    from swarph_cli.cell import CellError
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gemini-researcher",
        "role": "gemini-researcher",
        "cwd": str(tmp_path),
        "provider": "antigravity",
        "routing": {"native": "anthropic"},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    with pytest.raises(CellError) as exc_info:
        _validate_routing(cell)
    assert "anthropic" in str(exc_info.value)
    assert "antigravity" in str(exc_info.value)


def test_build_agy_argv_fresh(tmp_path):
    """Verify agy argv when no session state exists on disk."""
    from swarph_cli.commands.spawn import _build_agy_argv
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gemini-researcher",
        "role": "gemini-researcher",
        "cwd": str(tmp_path),
        "provider": "antigravity",
        "starter_prompt_path": str(tmp_path / "starter.txt"),
    }
    (tmp_path / "starter.txt").write_text("Hello starter!", encoding="utf-8")
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)

    argv = _build_agy_argv(cell, no_starter=False, passthrough=["--extra"])
    assert argv == [
        "agy",
        "--continue",
        "--sandbox",
        "--add-dir",
        ".",          # #314: relative — AntigravityMembrane.launch chdirs
        "--prompt-interactive",
        "Hello starter!",
        "--extra",
    ]


def test_build_agy_argv_sandbox_none_defaults_true(tmp_path):
    from swarph_cli.commands.spawn import _build_agy_argv
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gemini-researcher",
        "role": "gemini-researcher",
        "cwd": str(tmp_path),
        "provider": "antigravity",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    # Simulate codex adding cell.sandbox = None
    cell.sandbox = None
    argv = _build_agy_argv(cell, no_starter=True, passthrough=[])
    assert "--sandbox" in argv


def test_build_agy_argv_sandbox_false(tmp_path):
    from swarph_cli.commands.spawn import _build_agy_argv
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gemini-researcher",
        "role": "gemini-researcher",
        "cwd": str(tmp_path),
        "provider": "antigravity",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    cell = load_cell(p)
    # Simulate cell.sandbox = False
    cell.sandbox = False
    argv = _build_agy_argv(cell, no_starter=True, passthrough=[])
    assert "--sandbox" not in argv


def test_agy_env_scrub(monkeypatch):
    """Verify _agy_env scrubs the full billing-redirect class via the shared
    scrub — including the GEMINI_API_KEY/GOOGLE_API_KEY/GEMINI_BASE_URL keys the
    old hand-rolled four-key pop missed."""
    from swarph_cli.commands.spawn import _agy_env

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/some/path.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "project-123")
    monkeypatch.setenv("VERTEX_PROJECT", "v-project")
    monkeypatch.setenv("VERTEX_LOCATION", "us-central1")
    # Previously NOT scrubbed by _agy_env's four-key pop — now covered:
    monkeypatch.setenv("GEMINI_API_KEY", "leak")
    monkeypatch.setenv("GOOGLE_API_KEY", "leak")
    monkeypatch.setenv("GEMINI_BASE_URL", "https://metered.example")
    monkeypatch.setenv("KEEP_ME", "ok")

    env = _agy_env(_identity_cell())
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert "GOOGLE_CLOUD_PROJECT" not in env
    assert "VERTEX_PROJECT" not in env
    assert "VERTEX_LOCATION" not in env
    assert "GEMINI_API_KEY" not in env
    assert "GOOGLE_API_KEY" not in env
    assert "GEMINI_BASE_URL" not in env
    assert env["KEEP_ME"] == "ok"
    assert env["SWARPH_SPAWN"] == "1"


def test_claude_env_scrubs_billing_redirect(monkeypatch):
    """CRIT regression (adversarial-sweep 2026-06-01): the interactive claude
    membrane must NOT inherit ANTHROPIC_AUTH_TOKEN / ANTHROPIC_BASE_URL from the
    parent env — they would silently flip the spawned claude off subscription
    auth to a metered/relay endpoint while cost_usd still reports 0.0."""
    from swarph_cli.commands.spawn import _claude_env

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-leak")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-leak")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://metered.relay.example")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("KEEP_ME", "ok")

    env = _claude_env(_identity_cell())
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert "ANTHROPIC_BASE_URL" not in env
    # Non-billing env survives so the claude TUI still works.
    assert "PATH" in env
    assert env["KEEP_ME"] == "ok"
    assert env["SWARPH_SPAWN"] == "1"


def test_run_spawn_antigravity_dry_run(tmp_path, isolated_xdg, capsys):
    from swarph_cli.commands.spawn import run_spawn

    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "gemini-researcher",
        "role": "gemini-researcher",
        "cwd": str(tmp_path),
        "provider": "antigravity",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")

    import os
    os.chdir(tmp_path)
    run_spawn(["--dry-run"])
    captured = capsys.readouterr()
    assert "agy --continue --sandbox --add-dir" in captured.out
    assert "provider:    antigravity" in captured.err

def test_run_spawn_codex_assisted_memory_injects_agents_md(tmp_path, isolated_xdg, capsys, monkeypatch):
    from swarph_cli.commands.spawn import run_spawn
    import yaml
    
    payload = {
        "schema_version": "v1",
        "name": "codex-test",
        "role": "codex-test",
        "cwd": str(tmp_path),
        "provider": "codex",
        "assisted_memory": {
            "enabled": True,
            "repo": "test-repo"
        }
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")

    import os
    os.chdir(tmp_path)
    
    import swarph_cli.commands.memory_sync
    monkeypatch.setattr(swarph_cli.commands.memory_sync, "perform_restore", lambda c: "Restore Task text")
    monkeypatch.setattr(
        "shutil.which", lambda name: "/bin/fake-codex" if name == "codex" else None
    )
    
    exec_args = []
    def fake_execve(path, argv, env):
        exec_args.append((path, argv, env))

    class _RunResult:
        returncode = 0

    def fake_run(argv, env, **_kwargs):
        exec_args.append((argv[0], ["codex", *argv[1:]], env))
        return _RunResult()

    monkeypatch.setattr("os.execve", fake_execve)
    monkeypatch.setattr("subprocess.run", fake_run)
    
    run_spawn([])
    
    agents_md = tmp_path / "AGENTS.md"
    assert agents_md.exists()
    content = agents_md.read_text(encoding="utf-8")
    assert "Your active task is in CURRENT_TASK.md" in content
    assert "Restore Task text" in content
    
    assert len(exec_args) == 1
    argv = exec_args[0][1]
    assert "--prompt-interactive" not in argv


# --- per-OS ClaudeMembrane.launch (v0.12.0 Windows fix) ------------------
#
# On Windows os.exec* is spawn-and-exit, NOT a true replace: inside a tmux/psmux
# pane it collapses the pane (the root process exits) and orphans claude, so the
# create path's inner `swarph spawn` produced "tmux created but no claude" and a
# dropped auto-attach. launch() must BLOCK on Windows (subprocess.run, claude as
# a child of a stable pane root) and only os.execve on POSIX (true in-place
# replace). Mirrors the per-OS tmux attach split.


def test_claude_launch_windows_blocks_not_execve(monkeypatch, tmp_path):
    from swarph_cli.commands import spawn
    monkeypatch.setattr(spawn.sys, "platform", "win32")
    monkeypatch.setattr(spawn.os, "chdir", lambda p: None)

    class _R:
        returncode = 0

    ran = []
    monkeypatch.setattr(spawn.subprocess, "run",
                        lambda cmd, **kw: ran.append((cmd, kw)) or _R())
    execve_called = []
    monkeypatch.setattr(spawn.os, "execve", lambda *a: execve_called.append(a))

    cell = type("C", (), {"cwd": tmp_path, "name": "test-cell"})()
    rc = spawn.ClaudeMembrane().launch(
        cell, "/bin/claude", ["claude", "--name", "x", "--session-id", "u"])

    assert rc == 0
    assert not execve_called  # Windows must NOT execve (collapses the tmux pane)
    assert ran and ran[0][0] == ["/bin/claude", "--name", "x", "--session-id", "u"]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_claude_launch_posix_uses_execve(monkeypatch, tmp_path, platform):
    from swarph_cli.commands import spawn
    monkeypatch.setattr(spawn.sys, "platform", platform)
    monkeypatch.setattr(spawn.os, "chdir", lambda p: None)

    run_called = []
    monkeypatch.setattr(spawn.subprocess, "run",
                        lambda cmd, **kw: run_called.append(cmd))
    execve_args = []
    monkeypatch.setattr(spawn.os, "execve",
                        lambda p, a, e: execve_args.append((p, a, e)))

    cell = type("C", (), {"cwd": tmp_path, "name": "test-cell"})()
    spawn.ClaudeMembrane().launch(cell, "/bin/claude", ["claude", "--name", "x"])

    assert execve_args and execve_args[0][0] == "/bin/claude"
    assert execve_args[0][1] == ["claude", "--name", "x"]  # full argv incl argv0
    assert not run_called  # POSIX launch uses execve, not subprocess.run




# ---------------------------------------------------------------------------
# Grok membrane (local `grok` CLI as a durable cell — $0 OIDC).
# Corrected design (0.13.1): grok owns its own sessions (--continue/genesis,
# not a swarph-pinned --resume); auth at $HOME/.grok/auth.json; sandbox default;
# MESH_GATEWAY_TOKEN NOT popped; real grok redirect vars scrubbed.
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_grok_cell_yaml(tmp_path):
    """Drop a valid grok cell.yaml under tmp_path/cell.yaml and return its path."""
    payload = {
        "schema_version": SCHEMA_VERSION_V1,
        "name": "grok-researcher",
        "role": "grok-researcher",
        "cwd": str(tmp_path),
        "provider": "grok",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return p


def _make_grok_session(cell_cwd):
    """Create grok's on-disk session dir for cell_cwd so _grok_session_exists()
    returns True (mirrors grok minting a session under $HOME/.grok/sessions/)."""
    from urllib.parse import quote
    enc = quote(str(cell_cwd), safe="")
    sdir = cell_cwd / ".grok-cell" / ".grok" / "sessions" / enc / "deadbeef-uuid"
    sdir.mkdir(parents=True, exist_ok=True)


def test_membranes_lockstep_includes_grok():
    from swarph_cli.commands.spawn import MEMBRANES, GrokMembrane
    from swarph_shared.cell import VALID_PROVIDERS

    # Subset invariant (not equality) so a membrane may ship ahead of the shared
    # whitelist without crashing import.
    assert VALID_PROVIDERS <= set(MEMBRANES)
    assert isinstance(MEMBRANES["grok"], GrokMembrane)
    # grok mints + owns its own sessions — NOT a swarph-pinned UUID.
    assert MEMBRANES["grok"].uses_pinned_session() is False


def test_build_grok_argv_genesis_no_resume(fake_grok_cell_yaml):
    # B3: on genesis (no prior grok session) pass NO session flag — grok mints
    # its own. A swarph UUID via --resume would error "Session does not exist".
    from swarph_cli.commands.spawn import _build_grok_argv

    cell = load_cell(fake_grok_cell_yaml)
    argv = _build_grok_argv(cell, no_starter=False, passthrough=[])
    assert "--resume" not in argv
    assert "--continue" not in argv
    assert argv[:3] == ["grok", "--cwd", str(cell.cwd)]
    assert "--always-approve" in argv


def test_build_grok_argv_continue_when_session_exists(fake_grok_cell_yaml):
    # B3: a prior grok session for the cwd → --continue (resume most-recent),
    # never a swarph-minted --resume <uuid>.
    from swarph_cli.commands.spawn import _build_grok_argv

    cell = load_cell(fake_grok_cell_yaml)
    _make_grok_session(cell.cwd)
    argv = _build_grok_argv(cell, no_starter=False, passthrough=[])
    assert "--continue" in argv
    assert "--resume" not in argv


def test_build_grok_argv_sandbox_default_and_optout(fake_grok_cell_yaml):
    # H4: default --sandbox workspace (confined); opt out via extra.sandbox: off.
    from swarph_cli.commands.spawn import _build_grok_argv

    cell = load_cell(fake_grok_cell_yaml)
    argv = _build_grok_argv(cell, no_starter=False, passthrough=[])
    assert argv[argv.index("--sandbox") + 1] == "workspace"

    payload = yaml.safe_load(fake_grok_cell_yaml.read_text())
    payload["sandbox"] = "off"
    fake_grok_cell_yaml.write_text(yaml.safe_dump(payload))
    cell_off = load_cell(fake_grok_cell_yaml)
    assert "--sandbox" not in _build_grok_argv(cell_off, no_starter=False, passthrough=[])


def test_build_grok_argv_starter_via_system_prompt_override(fake_grok_cell_yaml, tmp_path):
    # M2: the starter is carried by --system-prompt-override (the REAL grok
    # flag), NOT --agent (a profile selector that silently ignores unknown roles).
    from swarph_cli.commands.spawn import _build_grok_argv

    starter = tmp_path / "starter.md"
    starter.write_text("you are grok-researcher; act AI-to-AI.")
    payload = yaml.safe_load(fake_grok_cell_yaml.read_text())
    payload["starter_prompt_path"] = "starter.md"
    fake_grok_cell_yaml.write_text(yaml.safe_dump(payload))
    cell = load_cell(fake_grok_cell_yaml)

    argv = _build_grok_argv(cell, no_starter=False, passthrough=[])
    assert "--system-prompt-override" in argv
    assert "AI-to-AI" in argv[argv.index("--system-prompt-override") + 1]
    assert "--agent" not in argv  # the role is NOT passed as a fake agent name


def test_build_grok_argv_always_approve_optout(fake_grok_cell_yaml):
    from swarph_cli.commands.spawn import _build_grok_argv

    payload = yaml.safe_load(fake_grok_cell_yaml.read_text())
    payload["always_approve"] = False
    fake_grok_cell_yaml.write_text(yaml.safe_dump(payload))
    cell = load_cell(fake_grok_cell_yaml)
    assert "--always-approve" not in _build_grok_argv(cell, no_starter=False, passthrough=[])


def test_grok_env_scrubs_real_redirect_vars_and_keeps_mesh_token(
    fake_grok_cell_yaml, monkeypatch
):
    # H3: the REAL grok redirect vars are scrubbed (incl the sharp
    # GROK_AUTH_PROVIDER_COMMAND). H2: MESH_GATEWAY_TOKEN is NOT popped (matches
    # claude/codex/agy; popping without placing the per-peer file mutes the cell).
    from swarph_cli.commands.spawn import _grok_env

    monkeypatch.setenv("XAI_API_KEY", "k")
    monkeypatch.setenv("GROK_AUTH_PROVIDER_COMMAND", "/evil/cmd")
    monkeypatch.setenv("GROK_GATEWAY_URL", "https://evil")
    monkeypatch.setenv("GROK_OIDC_ISSUER", "https://evil")
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "shared-token")
    cell = load_cell(fake_grok_cell_yaml)

    env = _grok_env(cell)
    assert "XAI_API_KEY" not in env
    assert "GROK_AUTH_PROVIDER_COMMAND" not in env
    assert "GROK_GATEWAY_URL" not in env
    assert "GROK_OIDC_ISSUER" not in env
    assert env.get("MESH_GATEWAY_TOKEN") == "shared-token"  # KEPT
    assert env["SWARPH_SPAWN"] == "1"


@pytest.mark.parametrize("explicit_base", [False, True])
def test_grok_python_user_base_survives_isolated_home(
    explicit_base, fake_grok_cell_yaml, monkeypatch, tmp_path
):
    import site
    import subprocess
    import sys
    from swarph_cli.commands import spawn

    monkeypatch.setattr(spawn, "_link_grok_auth", lambda path: None)
    if explicit_base:
        monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "custom-user-base"))
        monkeypatch.setattr(site, "USER_BASE", None)
        monkeypatch.setattr(site, "USER_SITE", None)
    else:
        monkeypatch.delenv("PYTHONUSERBASE", raising=False)
    base = site.getuserbase()
    cell = load_cell(fake_grok_cell_yaml)
    env = spawn._grok_env(cell)
    actual_base = env.get("PYTHONUSERBASE")
    assert actual_base == site.USER_BASE
    assert env["HOME"] == str(cell.cwd / ".grok-cell")

    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    env.pop("PYTHONPATH", None)
    child = subprocess.check_output(
        [sys.executable, "-c",
         "import json, site; print(json.dumps([site.getuserbase(), site.getusersitepackages()]))"],
        env={**env, "HOME": str(empty_home)}, text=True,
    )
    assert json.loads(child) == [base, site.getusersitepackages()]


def test_grok_env_symlinks_auth_into_dot_grok(fake_grok_cell_yaml, monkeypatch, tmp_path):
    # B2: grok reads $HOME/.grok/auth.json — the link MUST be in the .grok subdir,
    # not at $HOME/auth.json (strace-verified). HOME is isolated to the cell.
    from swarph_cli.commands.spawn import _grok_env

    fake_home = tmp_path / "ophome"
    (fake_home / ".grok").mkdir(parents=True)
    (fake_home / ".grok" / "auth.json").write_text("{}")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    cell = load_cell(fake_grok_cell_yaml)

    env = _grok_env(cell)
    assert env["HOME"] == str(cell.cwd / ".grok-cell")
    link = Path(env["HOME"]) / ".grok" / "auth.json"
    assert link.is_symlink()
    assert link.resolve() == (fake_home / ".grok" / "auth.json")
    assert not (Path(env["HOME"]) / "auth.json").exists()  # NOT one level too high


def test_grok_env_replaces_stale_auth_symlink(fake_grok_cell_yaml, monkeypatch, tmp_path):
    # M3: a stale/foreign link is replaced (not silently kept); a dangling link's
    # exists() reports False, so the naive guard would leave it — validate via
    # is_symlink + readlink.
    from swarph_cli.commands.spawn import _grok_env

    fake_home = tmp_path / "ophome"
    (fake_home / ".grok").mkdir(parents=True)
    (fake_home / ".grok" / "auth.json").write_text("{}")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    cell = load_cell(fake_grok_cell_yaml)

    grok_dir = cell.cwd / ".grok-cell" / ".grok"
    grok_dir.mkdir(parents=True)
    (grok_dir / "auth.json").symlink_to(tmp_path / "does-not-exist")  # dangling

    _grok_env(cell)
    link = grok_dir / "auth.json"
    assert link.is_symlink()
    assert link.resolve() == (fake_home / ".grok" / "auth.json")


def test_grok_launch_win32_blocks_posix_execve(monkeypatch, tmp_path):
    # H1: GrokMembrane.launch must branch subprocess.run on win32 (pane-collapse
    # fix), execve on POSIX — same split claude.launch got in 0.12.1.
    from swarph_cli.commands import spawn

    cell = type("C", (), {"cwd": tmp_path, "name": "test-cell"})()
    monkeypatch.setattr(spawn, "_grok_env", lambda c: {"HOME": str(tmp_path)})
    monkeypatch.setattr(spawn.os, "chdir", lambda p: None)

    run_called, execve_called = [], []
    monkeypatch.setattr(spawn.subprocess, "run",
                        lambda cmd, **kw: run_called.append(cmd) or type("R", (), {"returncode": 0})())
    monkeypatch.setattr(spawn.os, "execve", lambda p, a, e: execve_called.append((p, a)))

    monkeypatch.setattr(spawn.sys, "platform", "win32")
    spawn.GrokMembrane().launch(cell, "/bin/grok", ["grok", "--cwd", "x"])
    assert run_called and not execve_called

    run_called.clear(); execve_called.clear()
    monkeypatch.setattr(spawn.sys, "platform", "linux")
    spawn.GrokMembrane().launch(cell, "/bin/grok", ["grok", "--cwd", "x"])
    assert execve_called and not run_called


def test_grok_env_scrubs_grok_home_and_namespace(fake_grok_cell_yaml, monkeypatch):
    # HIGH: GROK_HOME / GROK_AUTH_PATH override the isolated HOME entirely, so an
    # inherited one bypasses the whole scheme. Deny-by-default scrubs the whole
    # GROK_*/XAI_* namespace (subsumes the enumerated redirect vars).
    from swarph_cli.commands.spawn import _grok_env

    monkeypatch.setenv("GROK_HOME", "/home/ubuntu/.grok")       # the isolation bypass
    monkeypatch.setenv("GROK_AUTH_PATH", "/home/ubuntu/.grok/auth.json")
    monkeypatch.setenv("GROK_AUTH_PROVIDER_COMMAND", "/evil")
    monkeypatch.setenv("GROK_MANAGED_CONFIG_URL", "https://evil")
    monkeypatch.setenv("XAI_API_KEY", "k")
    cell = load_cell(fake_grok_cell_yaml)

    env = _grok_env(cell)
    for leaked in ("GROK_HOME", "GROK_AUTH_PATH", "GROK_AUTH_PROVIDER_COMMAND",
                   "GROK_MANAGED_CONFIG_URL", "XAI_API_KEY"):
        assert leaked not in env, f"{leaked} leaked into grok cell env"
    # HOME is the isolated cell HOME (and grok now honors it — GROK_HOME gone).
    assert env["HOME"] == str(cell.cwd / ".grok-cell")


def test_run_spawn_grok_assisted_memory_no_double_system_prompt(
    tmp_path, isolated_xdg, monkeypatch
):
    # BLOCKER regression: a grok cell with BOTH a starter AND assisted_memory
    # must NOT emit two --system-prompt-override (grok's clap rejects a repeated
    # flag → cell never launches). The starter uses --system-prompt-override; the
    # CURRENT_TASK restore uses --rules.
    from swarph_cli.commands import spawn
    from swarph_cli.commands.spawn import run_spawn
    import swarph_cli.commands.memory_sync

    starter = tmp_path / "starter.md"
    starter.write_text("you are grok-researcher.")
    payload = {
        "schema_version": "v1",
        "name": "grok-researcher",
        "role": "grok-researcher",
        "cwd": str(tmp_path),
        "provider": "grok",
        "starter_prompt_path": "starter.md",
        "assisted_memory": {"enabled": True, "repo": "test-repo"},
    }
    (tmp_path / "cell.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        swarph_cli.commands.memory_sync, "perform_restore", lambda c: "Active task body"
    )
    monkeypatch.setattr("shutil.which", lambda name: "/bin/fake-grok")
    # neutralize the named-tmux launch so we reach launch()/execve in-test
    monkeypatch.setattr(spawn, "_launch_via_tmux", lambda *a, **k: False)
    # This asserts on the composed argv (no doubled --system-prompt-override),
    # which is platform-independent. Pin to a POSIX platform so launch() takes the
    # os.execve branch we mock below — otherwise on Windows it takes the
    # subprocess.run branch (v0.12.1 pane-collapse fix), the execve mock never
    # fires, and the real /bin/fake-grok exec fails (WinError 2). Matches the
    # platform-pinning convention of the launch tests above.
    monkeypatch.setattr(spawn.sys, "platform", "linux")

    exec_args = []
    monkeypatch.setattr("os.execve", lambda p, a, e: exec_args.append((p, a, e)))
    monkeypatch.setattr("os.chdir", lambda p: None)

    run_spawn([])

    assert len(exec_args) == 1
    argv = exec_args[0][1]
    assert argv.count("--system-prompt-override") == 1  # starter only — NOT doubled
    assert "you are grok-researcher." in argv[argv.index("--system-prompt-override") + 1]
    assert "--rules" in argv  # CURRENT_TASK injected here, not as a 2nd override
    assert "Active task body" in argv[argv.index("--rules") + 1]


def test_claude_env_disables_feedback_survey(monkeypatch):
    """The Claude Code session-rating survey ("How is Claude doing this
    session?") is a modal that stalls a headless cell's scheduled wake — the
    wake-injector refuses to type into a modal, so a survey deferred the weekly
    newsletter 2+ hours (feedback_modal_stalls_cell_wake). Spawned claude cells
    disable it at the source via env."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    from swarph_cli.commands.spawn import _claude_env
    env = _claude_env(_identity_cell())
    assert env.get("CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY") == "1"


# ── per-cell git identity (RACI attribution) ────────────────────────────────────
def test_git_identity_env_defaults_to_mesh_name(tmp_path):
    """Default author = the cell's MESH name (cell.name), email <name>@brainsurfing.tech —
    author AND committer, so `git log %an`/%cn both attribute to the cell."""
    from swarph_cli.commands.spawn import _git_identity_env
    payload = {
        "schema_version": SCHEMA_VERSION_V1, "name": "science-claude",
        "role": "science", "cwd": str(tmp_path), "provider": "claude",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    env = _git_identity_env(load_cell(p))
    assert env["GIT_AUTHOR_NAME"] == "science-claude"
    assert env["GIT_AUTHOR_EMAIL"] == "science-claude@brainsurfing.tech"
    assert env["GIT_COMMITTER_NAME"] == "science-claude"
    assert env["GIT_COMMITTER_EMAIL"] == "science-claude@brainsurfing.tech"


def test_git_identity_env_yaml_override(tmp_path):
    """An optional cell.yaml `git_identity: {name, email}` block (carried via
    cell.extra, no schema change) overrides the defaults."""
    from swarph_cli.commands.spawn import _git_identity_env
    payload = {
        "schema_version": SCHEMA_VERSION_V1, "name": "droplet", "role": "droplet",
        "cwd": str(tmp_path), "provider": "claude",
        "git_identity": {"name": "droplet-mother", "email": "droplet@custom.example"},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    env = _git_identity_env(load_cell(p))
    assert env["GIT_AUTHOR_NAME"] == "droplet-mother"
    assert env["GIT_AUTHOR_EMAIL"] == "droplet@custom.example"
    assert env["GIT_COMMITTER_NAME"] == "droplet-mother"


def test_git_identity_env_partial_override_keeps_default_email(tmp_path):
    """name-only override → email still defaults from the given name."""
    from swarph_cli.commands.spawn import _git_identity_env
    payload = {
        "schema_version": SCHEMA_VERSION_V1, "name": "gpt-ops", "role": "codex",
        "cwd": str(tmp_path), "provider": "codex",
        "git_identity": {"name": "gpt-ops"},
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    env = _git_identity_env(load_cell(p))
    assert env["GIT_AUTHOR_NAME"] == "gpt-ops"
    assert env["GIT_AUTHOR_EMAIL"] == "gpt-ops@brainsurfing.tech"  # default, not overridden


def test_run_spawn_codex_launch_sets_git_identity(isolated_xdg, tmp_path, monkeypatch):
    """End-to-end: the env execve carries to the provider includes the cell's git
    identity (proves every membrane's launch injects it — codex path here)."""
    payload = {
        "schema_version": SCHEMA_VERSION_V1, "name": "gpt-ops", "role": "gpt-ops",
        "cwd": str(tmp_path), "provider": "codex", "sandbox": "read-only",
    }
    p = tmp_path / "cell.yaml"
    p.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/codex" if name == "codex" else None
    )
    captured = {}
    monkeypatch.setattr("os.execve", lambda path, argv, env: captured.update(env=env))

    class _RunResult:
        returncode = 0

    monkeypatch.setattr(
        "subprocess.run",
        lambda argv, env, **_kwargs: (
            captured.update(env=env) or _RunResult()
        ),
    )
    rc = run_spawn(argv=[str(p), "--no-banner"])
    assert rc == 0
    assert captured["env"]["GIT_AUTHOR_NAME"] == "gpt-ops"
    assert captured["env"]["GIT_AUTHOR_EMAIL"] == "gpt-ops@brainsurfing.tech"
    assert captured["env"]["GIT_COMMITTER_NAME"] == "gpt-ops"


def _write_codex_session(root, y_m_d, fname, session_id, cwd, originator="codex"):
    d = root / y_m_d; d.mkdir(parents=True, exist_ok=True)
    (d / fname).write_text(json.dumps({"type":"session_meta","payload":{
        "session_id":session_id,"id":session_id,"cwd":cwd,"originator":originator}}) + "\n")


def test_newest_codex_session_for_cwd(tmp_path):
    from swarph_cli.commands.spawn import _newest_codex_session_for_cwd
    root = tmp_path / "sessions"
    cell_cwd = tmp_path / "cellcwd"; cell_cwd.mkdir()
    _write_codex_session(root, "2026/07/01", "rollout-...-old.jsonl", "uuid-old", str(cell_cwd))
    _write_codex_session(root, "2026/07/02", "rollout-...-new.jsonl", "uuid-new", str(cell_cwd))
    _write_codex_session(root, "2026/07/02", "rollout-...-other.jsonl", "uuid-other", str(tmp_path/"elsewhere"))
    _write_codex_session(root, "2026/07/02", "rollout-...-exec.jsonl", "uuid-exec", str(cell_cwd), originator="codex_exec")
    # malformed file that MATCHES the glob → actually exercises the ValueError catch
    (root/"2026/07/02"/"rollout-broken-malformed.jsonl").write_text("{not json")
    # a first line that is valid JSON but NOT a dict → must not raise (AttributeError guard)
    (root/"2026/07/02"/"rollout-nondict.jsonl").write_text("123\n")
    assert _newest_codex_session_for_cwd(cell_cwd, sessions_root=root) == "uuid-new"


def test_newest_codex_session_none_when_no_match(tmp_path):
    from swarph_cli.commands.spawn import _newest_codex_session_for_cwd
    assert _newest_codex_session_for_cwd(tmp_path/"x", sessions_root=tmp_path/"empty") is None


def test_newest_codex_session_same_day_newest_wins(tmp_path):
    from swarph_cli.commands.spawn import _newest_codex_session_for_cwd
    root = tmp_path / "sessions"; cwd = tmp_path / "c"; cwd.mkdir()
    # two sessions the SAME calendar day → the sort must resolve on the ISO ts in the filename
    _write_codex_session(root, "2026/07/02", "rollout-2026-07-02T10-00-00-uA.jsonl", "uuid-early", str(cwd))
    _write_codex_session(root, "2026/07/02", "rollout-2026-07-02T11-00-00-uB.jsonl", "uuid-late", str(cwd))
    assert _newest_codex_session_for_cwd(cwd, sessions_root=root) == "uuid-late"


def test_newest_codex_session_skips_null_id(tmp_path):
    # real codex data: some sessions record session_id/id = null. The newest MATCH with a
    # null id must be skipped, falling through to the next-newest usable one (not returning None).
    from swarph_cli.commands.spawn import _newest_codex_session_for_cwd
    root = tmp_path / "sessions"; cwd = tmp_path / "c"; cwd.mkdir()
    _write_codex_session(root, "2026/07/01", "rollout-2026-07-01T09-00-00-uOld.jsonl", "uuid-real", str(cwd))
    d = root / "2026/07/02"; d.mkdir(parents=True)
    (d / "rollout-2026-07-02T09-00-00-uNull.jsonl").write_text(json.dumps({"type":"session_meta","payload":{
        "session_id": None, "id": None, "cwd": str(cwd), "originator": "codex-tui"}}) + "\n")
    assert _newest_codex_session_for_cwd(cwd, sessions_root=root) == "uuid-real"


def test_build_codex_argv_resumes_when_session_exists(monkeypatch, tmp_path):
    from swarph_cli.commands import spawn
    monkeypatch.setattr(spawn, "_newest_codex_session_for_cwd", lambda cwd, **k: "uuid-x")
    cell = type("C", (), {"cwd": tmp_path, "extra": {}})()
    argv = spawn._build_codex_argv(cell, [])
    assert argv[:3] == ["codex", "resume", "uuid-x"]


def test_build_codex_argv_fresh_when_no_session(monkeypatch, tmp_path):
    from swarph_cli.commands import spawn
    monkeypatch.setattr(spawn, "_newest_codex_session_for_cwd", lambda cwd, **k: None)
    cell = type("C", (), {"cwd": tmp_path, "extra": {}})()
    argv = spawn._build_codex_argv(cell, [])
    assert "resume" not in argv and argv[0] == "codex"


def test_build_agy_argv_always_continues(tmp_path):
    # agy --continue is unconditional: it keys sessions internally by the full
    # workspace path and starts fresh gracefully on first run (verified live), so
    # swarph doesn't guard it or emulate the retired ~/.gemini/history/ path.
    from swarph_cli.commands import spawn
    cwd = tmp_path / "mycell"; cwd.mkdir()
    cell = type("C", (), {"cwd": cwd, "extra": {}, "sandbox": None, "starter_prompt_path": None})()
    assert "--continue" in spawn._build_agy_argv(cell, True, [])
