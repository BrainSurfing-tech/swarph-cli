import json
import sys

import pytest

from swarph_cli.commands.hooks import run_hooks


@pytest.mark.parametrize("argv", [["add", "cell-resilience"], ["init"]], ids=["add", "init"])
def test_reinstall_expands_stop_failure_to_all_errors(tmp_path, monkeypatch, argv):
    if argv == ["init"]:
        monkeypatch.setattr("swarph_cli.commands.gh_route.run_doctor", lambda: 0)

    settings_path = tmp_path / "settings.json"
    hooks_home = tmp_path / "hooks"
    hooks_home.mkdir()
    script = (hooks_home / "cell-resilience.sh").resolve()
    script.write_text("#!/bin/sh\n# legacy bundle\n", encoding="utf-8")
    installed = {"type": "command", "command": script.as_posix()}
    third_party = {"type": "command", "command": "my-rate-limit-hook", "timeout": 15}
    legacy_settings = {"hooks": {
        "StopFailure": [{"matcher": "rate_limit", "hooks": [installed, third_party]}],
    }}
    settings_path.write_text(json.dumps(legacy_settings), encoding="utf-8")

    assert run_hooks(argv, settings_path=settings_path, hooks_home=hooks_home) == 0
    migrated = json.loads(settings_path.read_text(encoding="utf-8"))
    entries = sorted(migrated["hooks"]["StopFailure"], key=lambda entry: entry["matcher"])
    assert [entry["matcher"] for entry in entries] == ["", "rate_limit"]
    wildcard, legacy = entries
    assert legacy["hooks"] == [third_party]
    (action,) = wildcard["hooks"]
    assert action["type"] == "command"
    if sys.platform == "win32":
        assert action["command"].endswith(f' "{script.as_posix()}"')
    else:
        assert action["command"] == str(script)

    assert run_hooks(argv, settings_path=settings_path, hooks_home=hooks_home) == 0
    assert json.loads(settings_path.read_text(encoding="utf-8")) == migrated
