import json
import os
import site
import sys
from datetime import datetime, timedelta, timezone

import pytest

from swarph_cli.commands.usage import run_usage


def _system_provides_generations() -> bool:
    """Load the probe by path. CI collects tests without a ``tests`` package."""
    fn = getattr(_system_provides_generations, "_fn", None)
    if fn is None:
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), "system_generations.py")
        spec = importlib.util.spec_from_file_location("_system_generations_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fn = module.system_provides_generations
        _system_provides_generations._fn = fn
    return fn()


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
def test_failed_read_keeps_prior_bytes(command, case, reason, monkeypatch, capsys, tmp_path):
    # Card #2126: a failed acquisition (timeout, command, schema, field)
    # is sync rc 1 with no generation; only a genuinely absent source
    # (binary not found) still succeeds.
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
    # rc 1 is the generation-commit contract. Where this system cannot
    # fsync a directory and take a file lock, the pre-generation sync
    # still leaves the prior bytes and commits nothing; its rc stays 0.
    supported = _system_provides_generations()
    assert sync() == (0 if case == "absent" or not supported else 1)
    assert reason in capsys.readouterr().out
    assert out.read_bytes() == b"untouched\n"
    if case != "absent":
        assert not (tmp_path / "usage" / "generations.db").exists()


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


def test_idle_dates_the_note_not_the_reading(command, capsys):
    from swarph_cli.usage import collect_rows, load_pool_map

    sample, stub, sync, out = command
    stub(f"print({json.dumps(sample)!r})")
    assert sync() == 0
    prior = json.loads(out.read_bytes())
    idle = {"schemaVersion": 1, "allowance": None, "reason": "server_sent_no_usage",
            "hint": 'Wait for "usage"'}
    stub(f"print({json.dumps(idle)!r})")
    start = datetime.now(timezone.utc)
    assert sync() == 0
    assert "swarph usage sync: Muse idle: server_sent_no_usage" in capsys.readouterr().out.splitlines()
    after = json.loads(out.read_bytes())
    note_at = datetime.fromisoformat(after.pop("note_at").replace("Z", "+00:00"))
    assert start <= note_at <= datetime.now(timezone.utc)
    assert after.pop("note") == 'hint: ' + json.dumps(idle["hint"]) + '; reason: "server_sent_no_usage"'
    assert after == prior
    rows = collect_rows(usage_dir=out.parent, pool_map=load_pool_map(),
                        now=datetime.fromisoformat(prior["read_at"].replace("Z", "+00:00")) + timedelta(hours=7))
    assert {r["window"]: r["stale"] for r in rows if r["window"] in prior["windows"]
            and r["source"] == prior["source"]} == {"5h": True, "week": True}


def test_first_idle_logs_only_and_single_line(command, capsys):
    _, stub, sync, out = command
    idle = {"schemaVersion": 1, "allowance": None, "reason": "idle\nagain"}
    stub(f"print({json.dumps(idle)!r})")
    assert sync() == 0
    assert r"swarph usage sync: Muse idle: idle\nagain" in capsys.readouterr().out.splitlines()
    assert not out.exists()


@pytest.mark.parametrize("change", [{"reason": None}, {"reason": "  "}, {"reason": 2},
                                    {"hint": 5}, {"schemaVersion": True}, {"omit": "allowance"}])
def test_malformed_idle_keeps_good_bytes(command, change, tmp_path):
    # Card #2126: malformed idle payloads are failed acquisitions (rc 1,
    # no new generation); the prior good bytes are untouched.
    sample, stub, sync, out = command
    stub(f"print({json.dumps(sample)!r})")
    assert sync() == 0
    prior = out.read_bytes()
    idle = {"schemaVersion": 1, "allowance": None, "reason": "idle", **change}
    if "omit" in idle:
        del idle[idle.pop("omit")]
    stub(f"print({json.dumps(idle)!r})")
    # rc 1 only where this system can fsync a directory and take a file lock.
    # The prior bytes stay either way. The product's own answer is not consulted.
    supported = _system_provides_generations()
    assert sync() == (1 if supported else 0)
    assert out.read_bytes() == prior
    if not supported:
        assert not (tmp_path / "usage" / "generations.db").exists()
        return
    import sqlite3 as _sqlite3
    with _sqlite3.connect("file:" + str(tmp_path / "usage"
                                        / "generations.db")
                          + "?mode=ro&immutable=1", uri=True) as _conn:
        assert [r[0] for r in _conn.execute(
            "SELECT seq FROM generations ORDER BY seq")] == [1]


@pytest.mark.parametrize("bad_prior", [b"not JSON", b"[]", b'{"windows": {}, "read_at":"bad"}'])
def test_idle_keeps_unusable_prior_bytes(command, bad_prior, tmp_path):
    # Card #2126: idle over a corrupt prior cannot annotate it (failed
    # acquisition, rc 1); the prior bytes are left untouched.
    _, stub, sync, out = command
    out.parent.mkdir()
    out.write_bytes(bad_prior)
    stub('print(\'{"schemaVersion":1,"allowance":null,"reason":"idle","hint":null}\')')
    supported = _system_provides_generations()
    assert sync() == (1 if supported else 0)
    assert out.read_bytes() == bad_prior
    assert not (tmp_path / "usage" / "generations.db").exists()
