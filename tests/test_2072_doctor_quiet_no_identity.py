"""Card #2072: the plugin's SessionStart hook (`gh-route doctor --quiet`) must not fail on a
box with no GitHub identity at all.

sec-daybreak (12-16) has no gh-identities.json and no cell yaml carrying github:. Its
SessionStart doctor exited 1, which Codex showed as "Hook failed rc=1" on every start. --quiet now
reports that state in one stdout line and exits 0. Every other exit code is unchanged: non-quiet
doctor is the `hooks init` gate and still refuses, and quiet doctor still fails on a partial
mapping, an unreadable json, a mapping named by the env var but missing, or no cell configs. The
router still denies the cell's real gh calls.
"""
from __future__ import annotations

import contextlib
import io
import json

import pytest

from swarph_cli import gh_identity as ghid
from swarph_cli.commands import gh_route


@pytest.fixture(params=["no-cells-dir", "yaml-without-github"])
def no_identity_box(request, tmp_path, monkeypatch):
    """A box with no mapping json and no yaml github: value, in both shapes."""
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.delenv(ghid.MAPPING_ENV, raising=False)   # the default path, not a named one
    monkeypatch.setattr(ghid, "DEFAULT_MAPPING_PATH", tmp_path / "absent.json")
    monkeypatch.setenv("SWARPH_SELF", "sec-daybreak")
    if request.param == "yaml-without-github":
        cells = cfg / "swarph" / "cells"
        cells.mkdir(parents=True)
        (cells / "sec-daybreak.yaml").write_text("name: sec-daybreak\n", encoding="utf-8")
    return tmp_path


def test_quiet_reports_no_identity_in_one_line_and_exits_0(no_identity_box, capsys):
    rc = gh_route.run_doctor(quiet=True)
    cap = capsys.readouterr()
    assert rc == 0
    assert len(cap.out.splitlines()) == 1
    assert "no GitHub identity" in cap.out
    assert "will be refused" in cap.out
    assert cap.err == ""


def test_non_quiet_still_refuses_the_same_box(no_identity_box, capsys):
    """hooks init calls run_doctor() without quiet and gates on rc 1 (hooks.py)."""
    rc = gh_route.run_doctor()
    assert rc == 1
    assert "DO NOT INSTALL THE HOOK" in capsys.readouterr().err


def test_the_router_still_denies_a_real_gh_call_on_that_box(no_identity_box):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = gh_route.run_hook(json.dumps({
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr view 1"},
        }))
    assert rc == 0
    assert json.loads(buf.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_quiet_still_fails_on_an_unreadable_mapping(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "gh-identities.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv(ghid.MAPPING_ENV, str(bad))
    assert gh_route.run_doctor(quiet=True) == 1


def test_quiet_still_fails_when_no_cell_config_can_be_read(tmp_path, monkeypatch, capsys):
    """A mapping exists but no cell config does: CANNOT EVALUATE stays a failure."""
    mp = tmp_path / "gh-identities.json"
    mp.write_text(json.dumps({"lab-ovh": "orchestrators-hue"}), encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv(ghid.MAPPING_ENV, str(mp))
    monkeypatch.setattr(gh_route, "_cells_on_this_box", lambda: [])
    assert gh_route.run_doctor(quiet=True) == 1
    assert "CANNOT EVALUATE" in capsys.readouterr().err


def test_quiet_still_fails_when_the_env_names_a_missing_mapping(tmp_path, monkeypatch, capsys):
    """Drop's O1: a mapping the operator NAMED but that is absent is a misconfiguration."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv(ghid.MAPPING_ENV, str(tmp_path / "named-but-absent.json"))
    assert gh_route.run_doctor(quiet=True) == 1
    assert "no GitHub identity mapping" in capsys.readouterr().err
