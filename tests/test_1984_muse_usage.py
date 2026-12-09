import json
import os
import site
import sys

import pytest

from swarph_cli.commands.usage import run_usage


@pytest.fixture
def command(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setattr(site, "getuserbase", lambda: str(tmp_path))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    sample = {"schemaVersion": 1, "allowance": {"asOfMs": 1796823948000,
              "tier": "Muse Code Power Usage", "source": "mint",
              "window": {"usedPercent": 0, "resetsAtMs": 1796840433000},
              "weekly": {"usedPercent": 40, "resetsAtMs": 1797206400000}}}
    def stub(code):
        body = "import sys\nassert sys.argv[1:] == ['usage', '--json']\n" + code
        if os.name == "nt":
            script = bin_dir / "stub.py"
            script.write_text(body)
            (bin_dir / "muse.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n')
        else:
            path = bin_dir / "muse"
            path.write_text(f"#!{sys.executable}\n" + body)
            path.chmod(0o700)
    def sync(*extra):
        return run_usage(["sync", "--state-root", str(tmp_path), "--codex-sessions",
                          str(tmp_path / "empty"), "--opencode-file", str(tmp_path / "missing"),
                          "--gateway", "", *extra])
    return sample, stub, sync, tmp_path / "usage/muse.json"


@pytest.mark.skipif(os.name != "posix", reason="POSIX cron PATH")
@pytest.mark.parametrize("layout", ["regular", "missing", "not-executable", "outside-link", "outside-bin"])
def test_cron_userbase_lookup(command, tmp_path, monkeypatch, capsys, layout):
    sample, stub, sync, out = command
    bin_dir = tmp_path / "bin"
    exe = bin_dir / "muse"
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    # Model the scheduling host: neither system directory contains Muse.
    monkeypatch.setattr("shutil.which", lambda _: None)
    if layout != "missing":
        stub(f"print({json.dumps(sample)!r})")
    if layout == "not-executable":
        exe.chmod(0o600)
    elif layout == "outside-link":
        exe.rename(tmp_path / "outside")
        exe.symlink_to(tmp_path / "outside")
    elif layout == "outside-bin":
        bin_dir.rename(tmp_path / "outside")
        bin_dir.symlink_to(tmp_path / "outside", target_is_directory=True)
    assert sync() == 0
    if layout == "regular":
        assert json.loads(out.read_bytes())["windows"]["week"]["used_percentage"] == 40
    else:
        assert not out.exists() and "binary not found" in capsys.readouterr().out


def test_distinct_subscription_windows(command):
    sample, stub, sync, out = command
    stub("print(" + repr(json.dumps(sample)) + ")")
    assert sync() == 0
    doc = json.loads(out.read_text())
    assert doc["windows"] == {
        "5h": {"used_percentage": 0, "resets_at": "2026-12-09T18:20:33Z"},
        "week": {"used_percentage": 40, "resets_at": "2026-12-14T00:00:00Z"}}
    assert (doc["read_at"], doc["tier"], doc["source"]) == (
        "2026-12-09T13:45:48Z", "Muse Code Power Usage", "muse usage --json")
    assert "note" not in doc


@pytest.mark.parametrize("case,reason", [("version", "schemaVersion"), ("missing", "resetsAtMs"),
                                          ("timeout", "timed out"), ("absent", "binary not found")])
def test_failed_read_keeps_prior_bytes(command, case, reason, monkeypatch, capsys):
    sample, stub, sync, out = command
    out.parent.mkdir()
    out.write_bytes(b"untouched\n")
    if case == "version":
        sample["schemaVersion"] = 2
    if case == "missing":
        del sample["allowance"]["weekly"]["resetsAtMs"]
    if case == "timeout":
        from swarph_cli.usage import muse
        monkeypatch.setattr(muse, "TIMEOUT_SECONDS", 0.1)
        stub("import time; time.sleep(2)")
    elif case != "absent":
        stub("print(" + repr(json.dumps(sample)) + ")")
    assert sync() == 0
    assert reason in capsys.readouterr().out
    assert out.read_bytes() == b"untouched\n"


def test_root_notes_are_quoted_and_dry_run_never_executes(command, tmp_path):
    sample, stub, sync, out = command
    sample.update(hint='a "quote"', reason="line\nnext")
    sample["allowance"]["hint"] = "not a root note"
    invoked = tmp_path / "invoked"
    stub(f"from pathlib import Path; Path({str(invoked)!r}).touch()\nprint({json.dumps(sample)!r})")
    assert sync("--dry-run") == 0
    assert not invoked.exists() and not out.exists()
    assert sync() == 0 and invoked.exists()
    assert json.loads(out.read_bytes())["note"] == (
        "hint: " + json.dumps(sample["hint"]) + "; reason: " + json.dumps(sample["reason"]))
