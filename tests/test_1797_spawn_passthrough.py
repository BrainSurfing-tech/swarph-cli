"""Carry provider arguments across the actual outer/inner spawn handoff."""
from __future__ import annotations

import base64
import json
import shlex
import subprocess
import sys

import pytest
import yaml

from swarph_cli.commands import spawn


EXTRA = ["-c", 'approvals_reviewer="auto_review"', "-c", 'label="two words and it\'s literal"', ";"]


@pytest.mark.parametrize("platform", ["linux", "win32"])
@pytest.mark.parametrize("reuse", [False, True], ids=["new-pane", "existing-pane"])
def test_spawn_passthrough_reaches_provider(platform, reuse, monkeypatch, tmp_path):
    role = "fixture"
    cwd = tmp_path / "workspace with spaces"
    cwd.mkdir()
    cells = tmp_path / "swarph" / "cells"
    cells.mkdir(parents=True)
    (cells / f"{role}.yaml").write_text(yaml.safe_dump({
        "schema_version": "v1", "name": role, "role": role, "cwd": str(cwd),
        "provider": "codex",
    }), encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for key in ("TMUX", "SWARPH_SPAWN", "SWARPH_CHANNEL", "SWARPH_CHANNEL_CELL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SWARPH_WIN_ACK", "1")
    monkeypatch.setattr(spawn.sys, "platform", platform)
    monkeypatch.setattr(spawn.sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(spawn, "_swarph_reentry_binary", lambda: "swarph")
    monkeypatch.setattr(spawn, "_newest_codex_session_for_cwd", lambda _: None)
    monkeypatch.setattr(spawn.shutil, "which", {"tmux": "tmux", "codex": "fixture-codex"}.get)

    created, launched = [], []

    def run(cmd, **_kwargs):
        if cmd[0] == "fixture-codex":
            launched.append(cmd[1:])
            return subprocess.CompletedProcess(cmd, 0)
        assert cmd[0] == "tmux"
        if cmd[1] == "has-session":
            return subprocess.CompletedProcess(cmd, 0 if reuse or created else 1)
        if cmd[1] == "kill-session":
            assert not reuse
            return subprocess.CompletedProcess(cmd, 0)
        assert cmd[:5] == ["tmux", "new-session", "-d", "-s", role]
        assert not created and not reuse
        created.append(cmd)
        if platform == "linux":
            assert cmd[5:9] == ["-c", str(cwd), "-e", "SWARPH_SPAWN=1"]
            if len(cmd) == 10:
                entry = shlex.split(cmd[9])
                assert entry[0] == "exec"
                inner = entry[1:]
            else:
                inner = cmd[9:]
        else:
            assert cmd[5:10] == ["--", "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass"]
            if cmd[10] == "-Command":
                # The legacy pane starts swarph directly but has no provider args.
                inner = shlex.split(cmd[11].split("; & ", 1)[1])
            else:
                assert cmd[10] == "-EncodedCommand"
                script = base64.b64decode(cmd[11]).decode("utf-16-le")
                inner = ["swarph", "spawn", role, "--", *EXTRA]
                native = subprocess.list2cmdline(inner[1:]).replace("'", "''")
                assert f"-FilePath 'swarph' -ArgumentList '{native}'" in script
        assert inner[:2] == ["swarph", "spawn"]
        with monkeypatch.context() as pane:
            pane.setenv("TMUX", "fixture")
            pane.setenv("SWARPH_SPAWN", "1")
            pane.chdir(cwd)
            assert spawn.run_spawn([*inner[2:]]) == 0
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(spawn.subprocess, "run", run)
    monkeypatch.setattr(spawn.os, "execve", lambda _exe, argv, _env: launched.append(argv[1:]))
    assert spawn.run_spawn([role, "--no-banner", "--", *EXTRA]) == 0
    if reuse:
        assert not created and not launched
    else:
        assert len(created) == 1
        assert launched == [["-C", ".", "-s", "workspace-write", "-a", "on-request", *EXTRA]]


@pytest.mark.skipif(sys.platform != "win32", reason="exercises native Windows PowerShell")
def test_windows_pane_preserves_native_argv(monkeypatch, tmp_path):
    # Python accepts "spawn" as a script filename, so it can serve as the
    # native executable that records arguments without starting a real cell.
    cwd = tmp_path / "workspace with spaces"
    cwd.mkdir()
    (cwd / "spawn").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "Path('received.json').write_text(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(spawn, "_swarph_reentry_binary", lambda: sys.executable)
    command = spawn._tmux_session_command("tmux", "fixture", cwd, extra_args=["--", *EXTRA])
    subprocess.run(command[command.index("--") + 1:], check=True, timeout=25)
    assert json.loads((cwd / "received.json").read_text(encoding="utf-8")) == [
        "fixture", "--", *EXTRA,
    ]
