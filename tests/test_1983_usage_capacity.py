import json
import os
import stat
import types
from datetime import datetime, timedelta, timezone

import pytest

from swarph_cli.commands.usage import run_usage


def reading(root, percent, at, reset, window="5h"):
    directory = root / "usage"
    directory.mkdir(exist_ok=True)
    (directory / "openai.json").write_text(json.dumps({
        "provider": "openai", "plan": "fixture", "read_at": at,
        "windows": {window: {"used_percentage": percent, "resets_at": reset}},
    }))
    return run_usage(["record", "--state-root", str(root)])


def test_record_is_private_and_idempotent(tmp_path, capsys):
    assert reading(tmp_path, 82, "2026-01-01T04:00:00Z", "2026-01-01T05:00:00Z") == 0
    data, = (tmp_path / "usage/history").glob("*.jsonl")
    original = data.read_bytes()
    assert json.loads(original)["used_pct"] == 82
    if os.name == "posix":
        assert stat.S_IMODE(data.stat().st_mode) == 0o600
    assert run_usage(["record", "--state-root", str(tmp_path)]) == 0
    assert "0 readings added" in capsys.readouterr().out
    assert data.read_bytes() == original


def report(root, capsys, rows, pool="OpenAI"):
    file = root / "obligations.json"
    file.write_text(json.dumps({"obligations": rows}))
    capsys.readouterr()
    assert run_usage(["capacity", "--pool", pool, "--windows", "4", "--state-root",
                      str(root), "--obligations-file", str(file), "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def covered(root, start_hour, pct):
    start = datetime(2026, 1, 1, start_hour, tzinfo=timezone.utc)
    reset = (start + timedelta(hours=5)).isoformat()
    for i in range(10):
        assert reading(root, pct(i), (start + timedelta(minutes=30*i)).isoformat(), reset) == 0


def test_hit_time_clean_window_and_mixed_step_rates(tmp_path, capsys):
    covered(tmp_path, 0, lambda i: 75 if i < 8 else 100)
    covered(tmp_path, 5, lambda i: 30)
    def closed(i, step, start, stop, outcome):
        return dict(id=i, step=step, closed_by="gpt-ops", close_outcome=outcome,
                    taken_at=f"2026-01-01T{start}:00Z", closed_at=f"2026-01-01T{stop}:00Z")
    rows = [closed(1, "build", "00:30", "02:00", "pass"),
            closed(2, "validate", "03:30", "04:00", "fail")]
    clean, hit = report(tmp_path, capsys, rows + rows[:1])
    assert (clean["cap_hit"], clean["used_pct"], clean["coverage"]) == ("no", 30, "COMPLETE")
    assert (hit["cap_hit"], hit["hit_at"], hit["seconds_to_hit"]) == (
        "yes", "2026-01-01T04:00:00Z", 14400)
    assert hit["attribution"] == "ESTIMATE"
    build = hit["steps"]["build"]
    assert (build["by_outcome"], build["held_seconds"], build["allocated_pct"]) == (
        {"pass": 1}, 5400, 75)
    assert build["rows_per_10pct"] == pytest.approx(1/7.5)
    assert hit["steps"]["validate"]["by_outcome"] == {"fail": 1}


def test_gap_and_reset_boundary_are_not_clean(tmp_path, capsys):
    end = "2026-01-08T00:00:00Z"
    for time, pct in [("2026-01-01T00:00:00Z", 20), ("2026-01-07T23:59:00Z", 90),
                      (end, 100)]:
        assert reading(tmp_path, pct, time, end, "weekly") == 0
    row, = report(tmp_path, capsys, [])
    assert (row["coverage"], row["cap_hit"], row["used_pct"]) == ("INCOMPLETE", "unknown", 90)


@pytest.mark.parametrize("flag", [{"state": "STATE_LIMITED"}, {"reached": True}])
def test_provider_flag_and_shared_closer_without_a_percent(tmp_path, capsys, flag):
    directory = tmp_path / "usage"
    directory.mkdir()
    for day, end in [(1, 2), (2, 3)]:
        (directory / "grok.json").write_text(json.dumps({
            "read_at": f"2026-01-0{day}T01:00:00Z", "provider": "grok",
            "windows": {"additional": {"resets_at": f"2026-01-0{end}T00:00:00Z", **flag}},
        }))
        assert run_usage(["record", "--state-root", str(tmp_path)]) == 0
    work = dict(id=1, closed_by="grok-bot", step="research", close_outcome="pass",
                closed_at="2026-01-02T03:00:00Z")
    current, first = report(tmp_path, capsys, [work], "Grok subscription")
    assert current["membership"] == "SHARED"
    assert current["coverage"] == "INCOMPLETE" and current["cap_hit"] == "unknown"
    assert current["hit_at"] == "2026-01-02T01:00:00Z" and current["seconds_to_hit"] == 3600
    assert current["steps"]["other"] == dict(by_outcome={"pass": 1}, held_seconds=None,
                                             allocated_pct=None, rows_per_10pct=None)
    assert first["starts_at"] is None and first["seconds_to_hit"] is None


def test_failed_board_read_preserves_quota_without_inventing_work(tmp_path, monkeypatch, capsys):
    from swarph_cli.commands import usage
    assert reading(tmp_path, 72, "2026-01-01T04:00:00Z", "2026-01-01T05:00:00Z") == 0
    capsys.readouterr()
    monkeypatch.setattr(usage, "_resolve_token", lambda *_: "fixture")
    monkeypatch.setattr(usage, "_http_get_json", lambda *_: (503, {}))
    assert run_usage(["capacity", "--as", "fixture", "--state-root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "observed consumed %=72" in out and "work=unavailable" in out


def test_rerecord_from_two_processes_adds_one_line(tmp_path):
    import subprocess
    import sys
    assert reading(tmp_path, 10, "2026-01-01T01:00:00Z", "2026-01-01T05:00:00Z") == 0
    src = tmp_path / "usage/openai.json"
    doc = json.loads(src.read_bytes())
    doc.update(read_at="2026-01-01T02:00:00Z")
    src.write_text(json.dumps(doc))
    code = "import sys; from swarph_cli.commands.usage import run_usage; sys.exit(run_usage(sys.argv[1:]))"
    children = [subprocess.Popen([sys.executable, "-c", code, "record", "--state-root", str(tmp_path)],
                                 stdout=subprocess.PIPE, text=True) for _ in range(2)]
    results = [p.communicate(timeout=60)[0].strip() for p in children]
    assert all(p.returncode == 0 for p in children)
    assert sorted(results) == ["0 readings added", "1 readings added"]
    assert len(next((tmp_path / "usage/history").glob("*.jsonl")).read_bytes().splitlines()) == 2


def test_single_step_rate_and_coverage_boundary(tmp_path, capsys):
    end = "2026-01-01T05:00:00Z"
    row = dict(id=1, closed_by="gpt-ops", step="build", close_outcome="pass",
               taken_at="2026-01-01T02:00:00Z", closed_at="2026-01-01T03:00:00Z")
    reading(tmp_path, 2, "2026-01-01T00:01:00Z", end)
    sparse, = report(tmp_path, capsys, [row])
    assert (sparse["coverage"], sparse["cap_hit"], sparse["steps"]["build"]["rows_per_10pct"]) == (
        "INCOMPLETE", "unknown", None)
    covered(tmp_path, 0, lambda i: 20)
    full, = report(tmp_path, capsys, [row])
    assert (full["coverage"], full["attribution"], full["steps"]["build"]["rows_per_10pct"]) == (
        "COMPLETE", "ESTIMATE", 0.5)
    assert full["steps"]["build"]["rate_label"] == "ESTIMATE"


@pytest.mark.parametrize("localized", [False, True])
def test_bad_history_counted_without_echo_rewrite_or_invented_coverage(tmp_path, capsys, localized):
    covered(tmp_path, 0, lambda i: 20)
    covered(tmp_path, 5, lambda i: 30)
    history, = (tmp_path / "usage/history").glob("*.jsonl")
    valid = history.read_bytes()
    bad = (json.dumps(dict(pool="OpenAI", window="5h", used_pct="private-marker",
                           read_at="2026-01-01T01:00:00Z", resets_at="2026-01-01T05:00:00Z")).encode()
           if localized else b"private-marker\xff")
    history.write_bytes(valid + bad)
    assert reading(tmp_path, 10, "2026-01-01T01:01:00Z", "2026-01-01T05:00:00Z") == 0
    updated = history.read_bytes()
    original = valid + bad
    assert updated.startswith(original)
    assert updated[len(original):].startswith((b"\n{", b"\r\n{"))
    recorded = capsys.readouterr()
    assert "skipped 1 malformed" in recorded.err and "private-marker" not in recorded.err + recorded.out
    assert run_usage(["capacity", "--pool", "OpenAI", "--state-root", str(tmp_path),
                      "--obligations-file", str(_empty_export(tmp_path)), "--json"]) == 0
    result = capsys.readouterr()
    assert "skipped 1 malformed" in result.err and "private-marker" not in result.err + result.out
    later, earlier = json.loads(result.out)
    assert earlier["coverage"] == "INCOMPLETE" and earlier["cap_hit"] == "unknown"
    assert later["coverage"] == ("COMPLETE" if localized else "INCOMPLETE")


def _empty_export(root):
    path = root / "obligations.json"
    path.write_text('{"obligations":[]}')
    return path


# Card #2181: per-pool isolation for `usage record` and the narrow snapshot
# symlink allowance. End-to-end tests go through run_usage; the rule-level
# tests call capacity._snapshot directly. Refusal tests that also hold on
# Windows run everywhere; only tests whose PASSING needs posix skip there.

def _doc2181(directory, filename, percent=42):
    (directory / filename).write_text(json.dumps({
        "provider": "fixture", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": percent,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))


def _link2181(link, target):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")


def _hist2181(root, pool):
    return root / "usage/history" / (pool + ".jsonl")


def _record2181(root):
    return run_usage(["record", "--state-root", str(root)])


def test_2181_refused_before_good_still_records_good(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    _link2181(directory / "claude.json", "2181-no-such-target.json")
    _doc2181(directory, "openai.json")
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: Claude\n"
    assert not _hist2181(tmp_path, "Claude").exists()
    assert json.loads(_hist2181(tmp_path, "OpenAI").read_text())["used_pct"] == 42


def test_2181_refused_after_good_still_records_good(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    _doc2181(directory, "openai.json")
    _link2181(directory / "opencode.json", "2181-no-such-target.json")
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: opencode\n"
    assert json.loads(_hist2181(tmp_path, "OpenAI").read_text())["used_pct"] == 42
    assert not _hist2181(tmp_path, "opencode").exists()


def test_2181_two_refused_pools_both_named(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    _link2181(directory / "claude.json", "2181-no-such-target.json")
    _link2181(directory / "openai.json", "2181-no-such-target.json")
    _doc2181(directory, "opencode.json")
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: Claude, OpenAI\n"
    assert _hist2181(tmp_path, "opencode").exists()


def test_2181_good_symlink_records(tmp_path, capsys):
    if os.name != "posix":
        pytest.skip("posix symlink snapshot rule: product refuses every link off-posix")
    directory = tmp_path / "usage"
    directory.mkdir()
    directory.chmod(0o755)  # folder rule: tight before any link is read
    target = tmp_path / "target-2181.json"
    target.write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": 82,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    target.chmod(0o644)
    _link2181(directory / "openai.json", str(target))
    assert _record2181(tmp_path) == 0
    assert capsys.readouterr().out == "1 readings added\n"
    assert json.loads(_hist2181(tmp_path, "OpenAI").read_text())["used_pct"] == 82


def test_2181_symlink_refused_when_not_posix(tmp_path, monkeypatch):
    # Runs everywhere. On a real non-posix runner the link and the refusal
    # are the real case (no simulation); only the module under test gets
    # the stand-in for os where the runner may not be one (posix), per lab after #10256.
    # The product refuses every link off-posix before any ownership check.
    from swarph_cli.usage import capacity as capacity2181
    directory = tmp_path / "usage"
    directory.mkdir()
    target = tmp_path / "target-2181.json"
    target.write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": 82,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    target.chmod(0o644)
    link = directory / "openai.json"
    try:
        os.symlink(str(target), link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    if os.name == "posix":
        fake_os = types.ModuleType("os")
        fake_os.__dict__.update(os.__dict__)
        fake_os.name = "nt"
        monkeypatch.setattr(capacity2181, "os", fake_os)
    with pytest.raises(ValueError):
        capacity2181._snapshot(link)
    # Control under the same conditions: a non-link still reads.
    regular = directory / "claude.json"
    _doc2181(directory, "claude.json")
    with capacity2181._snapshot(regular) as source:
        assert json.load(source)["windows"]["5h"]["used_percentage"] == 42


def _foreign_link_owner2181(monkeypatch, link):
    # Only the LINK path reports a foreign uid; the real target stays
    # owned by the runner. geteuid itself is never patched.
    real_lstat = os.lstat
    foreign = os.geteuid() + 1
    link_fs = os.fspath(link)

    def fake_lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if os.fspath(path) == link_fs:
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev,
                                   st.st_nlink, foreign, st.st_gid,
                                   st.st_size, st.st_atime, st.st_mtime,
                                   st.st_ctime))
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)


def test_2181_foreign_owned_link_refused_at_snapshot(tmp_path, monkeypatch):
    if os.name != "posix" or not hasattr(os, "geteuid"):
        pytest.skip("link-ownership check is posix-only")
    from swarph_cli.usage import capacity as capacity2181
    directory = tmp_path / "usage"
    directory.mkdir()
    directory.chmod(0o755)  # folder rule: tight so the link check refuses
    target = tmp_path / "target-2181.json"
    target.write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": 82,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    target.chmod(0o644)
    link = directory / "openai.json"
    _link2181(link, str(target))
    _foreign_link_owner2181(monkeypatch, link)
    with pytest.raises(ValueError):
        capacity2181._snapshot(link)


def test_2181_own_link_reads_at_snapshot(tmp_path):
    if os.name != "posix" or not hasattr(os, "geteuid"):
        pytest.skip("link-ownership check is posix-only")
    from swarph_cli.usage import capacity as capacity2181
    directory = tmp_path / "usage"
    directory.mkdir()
    directory.chmod(0o755)  # folder rule: tight before any link is read
    target = tmp_path / "target-2181.json"
    target.write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": 82,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    target.chmod(0o644)
    link = directory / "openai.json"
    _link2181(link, str(target))
    assert os.lstat(link).st_uid == os.geteuid()
    with capacity2181._snapshot(link) as source:
        assert json.load(source)["windows"]["5h"]["used_percentage"] == 82


def test_2181_link_to_link_refused(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    target = tmp_path / "target-2181.json"
    target.write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": 82,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    target.chmod(0o644)
    _link2181(tmp_path / "mid-2181.json", str(target))
    _link2181(directory / "openai.json", str(tmp_path / "mid-2181.json"))
    _doc2181(directory, "claude.json")
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: OpenAI\n"
    assert _hist2181(tmp_path, "Claude").exists()


@pytest.mark.parametrize("mode", [0o664, 0o602], ids=["group-writable", "other-writable"])
def test_2181_writable_target_refused(tmp_path, capsys, mode):
    directory = tmp_path / "usage"
    directory.mkdir()
    target = tmp_path / "target-2181.json"
    target.write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": 82,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    target.chmod(mode)
    _link2181(directory / "openai.json", str(target))
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: OpenAI\n"


def _padded2181(size):
    base = {"provider": "fixture", "plan": "fixture",
            "read_at": "2026-01-01T04:00:00Z",
            "windows": {"5h": {"used_percentage": 55,
                               "resets_at": "2026-01-01T05:00:00Z"}},
            "pad": ""}
    base["pad"] = "x" * (size - len(json.dumps(base).encode()))
    raw = json.dumps(base)
    assert len(raw.encode()) == size
    return raw


def test_2181_oversize_target_refused(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    target = tmp_path / "target-2181.json"
    target.write_text(_padded2181(65537))
    target.chmod(0o644)
    _link2181(directory / "openai.json", str(target))
    _doc2181(directory, "claude.json")
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: OpenAI\n"
    assert _hist2181(tmp_path, "Claude").exists()


def test_2181_at_cap_target_reads(tmp_path, capsys):
    if os.name != "posix":
        pytest.skip("posix symlink snapshot rule: product refuses every link off-posix")
    directory = tmp_path / "usage"
    directory.mkdir()
    directory.chmod(0o755)  # folder rule: tight before any link is read
    target = tmp_path / "target-2181.json"
    target.write_text(_padded2181(65536))
    target.chmod(0o644)
    _link2181(directory / "openai.json", str(target))
    assert _record2181(tmp_path) == 0
    assert capsys.readouterr().out == "1 readings added\n"
    assert json.loads(_hist2181(tmp_path, "OpenAI").read_text())["used_pct"] == 55


def _tight_folder2181(directory):
    # Folder rule: a tight folder, so the named check refuses, not the gate.
    directory.chmod(0o755)


def test_2181_grown_target_refused_at_snapshot(tmp_path, monkeypatch):
    # Size-on-read matters: fstat reports a small size but the read yields
    # more than the cap, so the snapshot must still refuse. Deterministic:
    # only st_size is faked; the bytes come from the real file.
    if os.name != "posix":
        pytest.skip("posix symlink snapshot rule: product refuses every link off-posix")
    from swarph_cli.usage import capacity as capacity2181
    directory = tmp_path / "usage"
    directory.mkdir()
    _tight_folder2181(directory)
    target = tmp_path / "target-2181.json"
    target.write_text(_padded2181(65537))
    target.chmod(0o644)
    link = directory / "openai.json"
    _link2181(link, str(target))
    real_fstat = os.fstat

    def fake_fstat(fd, *args, **kwargs):
        st = real_fstat(fd, *args, **kwargs)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev,
                               st.st_nlink, st.st_uid, st.st_gid, 100,
                               st.st_atime, st.st_mtime, st.st_ctime))

    monkeypatch.setattr(os, "fstat", fake_fstat)
    with pytest.raises(ValueError):
        capacity2181._snapshot(link)


def test_2181_oversize_target_refused_despite_small_reads(tmp_path, monkeypatch):
    # Size-at-open matters: the real file is over the cap but reads return
    # only a small valid prefix, so only the fstat size check can refuse.
    if os.name != "posix":
        pytest.skip("posix symlink snapshot rule: product refuses every link off-posix")
    from swarph_cli.usage import capacity as capacity2181
    directory = tmp_path / "usage"
    directory.mkdir()
    _tight_folder2181(directory)
    target = tmp_path / "target-2181.json"
    target.write_text(_padded2181(65537))
    target.chmod(0o644)
    link = directory / "openai.json"
    _link2181(link, str(target))
    calls = []

    def fake_read(fd, n):
        calls.append(n)
        if len(calls) == 1:
            return b'{"provider": "fixture"}'
        return b""

    monkeypatch.setattr(os, "read", fake_read)
    with pytest.raises(ValueError):
        capacity2181._snapshot(link)


def test_2181_fifo_target_refused_without_hang(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    _tight_folder2181(directory)
    fifo = tmp_path / "fifo-2181"
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO creation unavailable: no os.mkfifo")
    try:
        os.mkfifo(fifo)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"FIFO creation unavailable: {exc}")
    _link2181(directory / "openai.json", str(fifo))
    _doc2181(directory, "claude.json")
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: OpenAI\n"
    assert _hist2181(tmp_path, "Claude").exists()


def test_2181_fifo_with_valid_json_still_refused(tmp_path, capsys):
    # A FIFO fed valid snapshot JSON must still refuse: without the
    # S_ISREG check the staged bytes would read cleanly to EOF and
    # record. The writer stages the bytes and closes before record runs,
    # so the read is deterministic; O_NONBLOCK plus a join timeout keep
    # a failure from hanging.
    import threading
    if os.name != "posix":
        pytest.skip("posix symlink snapshot rule: FIFO snapshot case needs posix")
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO creation unavailable: no os.mkfifo")
    directory = tmp_path / "usage"
    directory.mkdir()
    _tight_folder2181(directory)
    fifo = tmp_path / "fifo-valid-2181"
    try:
        os.mkfifo(fifo)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"FIFO creation unavailable: {exc}")
    os.chmod(fifo, 0o644)
    try:
        os.symlink(str(fifo), directory / "openai.json")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    doc = json.dumps({
        "provider": "fixture", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": 82,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }).encode()
    staged = threading.Event()
    release = threading.Event()

    def feed():
        # Stage the bytes, then close the write end while holding a read
        # end: the reader sees data followed by clean EOF (a second read
        # with a writer still open would raise EAGAIN instead). Nothing
        # here blocks: O_NONBLOCK opens, one small write, close.
        try:
            wfd = os.open(str(fifo), os.O_RDWR | os.O_NONBLOCK)
        except OSError:
            return
        try:
            os.write(wfd, doc)
            holder = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            try:
                os.close(wfd)
            except OSError:
                pass
            return
        try:
            os.close(wfd)
            staged.set()
            release.wait(timeout=30)
        finally:
            try:
                os.close(holder)
            except OSError:
                pass

    worker = threading.Thread(target=feed, daemon=True)
    worker.start()
    assert staged.wait(timeout=30), "FIFO writer did not stage snapshot JSON"
    try:
        _doc2181(directory, "claude.json")
        assert _record2181(tmp_path) == 1
        result = capsys.readouterr()
        assert result.out == ""
        assert result.err == "swarph usage record: pools failed: OpenAI\n"
        assert _hist2181(tmp_path, "Claude").exists()
    finally:
        release.set()
        worker.join(timeout=30)
        assert not worker.is_alive(), "FIFO writer thread hung"


def test_2181_unreadable_pool_isolates_neighbors(tmp_path, capsys):
    # A mode-000 snapshot fails with OSError (not ValueError); the good
    # pools before (Claude) and after (opencode) it in mapping order still
    # record, and only OpenAI is named.
    if os.name != "posix":
        pytest.skip("posix file-mode snapshot case: mode-000 refusal needs posix")
    directory = tmp_path / "usage"
    directory.mkdir()
    _doc2181(directory, "claude.json")
    blocked = directory / "openai.json"
    _doc2181(directory, "openai.json")
    blocked.chmod(0o000)
    try:
        with open(blocked, "rb"):
            pass
    except OSError:
        pass
    else:
        pytest.skip("unreadable-file simulation unavailable: mode 000 still opens (root?)")
    try:
        _doc2181(directory, "opencode.json")
        assert _record2181(tmp_path) == 1
        result = capsys.readouterr()
        assert result.out == ""
        assert result.err == "swarph usage record: pools failed: OpenAI\n"
        assert json.loads(_hist2181(tmp_path, "Claude").read_text())["used_pct"] == 42
        assert json.loads(_hist2181(tmp_path, "opencode").read_text())["used_pct"] == 42
        assert not _hist2181(tmp_path, "OpenAI").exists()
    finally:
        blocked.chmod(0o644)


def test_2181_symlinked_history_file_refused(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    _doc2181(directory, "openai.json")
    _doc2181(directory, "claude.json")
    history = directory / "history"
    history.mkdir()
    outside = tmp_path / "outside-2181.jsonl"
    outside.write_text("")
    _link2181(history / "OpenAI.jsonl", str(outside))
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: OpenAI\n"
    assert _hist2181(tmp_path, "Claude").exists()


def test_2181_symlinked_history_dir_still_fatal(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    _doc2181(directory, "openai.json")
    real = tmp_path / "real-history-2181"
    real.mkdir()
    _link2181(directory / "history", str(real))
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert "pools failed" not in result.err
    assert "invalid or unreadable" in result.err


def test_large_holder_fetch_keeps_work_without_a_limit(tmp_path, monkeypatch, capsys):
    from urllib.parse import parse_qs, urlsplit
    from swarph_cli.commands import usage

    covered(tmp_path, 0, lambda i: 20)
    capsys.readouterr()
    seen = []
    def fetch(url, token):
        query = parse_qs(urlsplit(url).query)
        seen.append(query)
        rows = [dict(id=i, holder="gpt-ops", closed_by="gpt-ops", close_outcome="pass",
                     step="build", closed_at="2025-12-31T12:00:00Z") for i in range(1295)]
        rows[-1].update(taken_at="2026-01-01T01:00:00Z", closed_at="2026-01-01T01:30:00Z")
        return 200, {"obligations": rows, "truncated": False}
    monkeypatch.setattr(usage, "_resolve_token", lambda *_: "fixture")
    monkeypatch.setattr(usage, "_http_get_json", fetch)
    assert run_usage(["capacity", "--pool", "OpenAI", "--as", "fixture", "--state-root",
                      str(tmp_path), "--json"]) == 0
    assert seen == [{"holder": ["gpt-ops"], "status": ["closed"]}]
    period, = json.loads(capsys.readouterr().out)
    build = period["steps"]["build"]
    assert build["by_outcome"] == {"pass": 1}
    assert build["held_seconds"] == 1800
    assert (build["rows_per_10pct"], build["rate_label"]) == (0.5, "ESTIMATE")


@pytest.mark.parametrize("metadata", [{"truncated": True}, {}], ids=["truncated", "missing"])
def test_holder_must_confirm_complete_before_reporting_work(tmp_path, monkeypatch, capsys, metadata):
    from swarph_cli.commands import usage

    covered(tmp_path, 0, lambda i: 20)
    capsys.readouterr()
    row = dict(id=1, closed_by="gpt-ops", step="build", close_outcome="pass",
               taken_at="2026-01-01T01:00:00Z", closed_at="2026-01-01T01:30:00Z")
    monkeypatch.setattr(usage, "_resolve_token", lambda *_: "fixture")
    monkeypatch.setattr(usage, "_http_get_json", lambda *_: (200, {"obligations": [row], **metadata}))
    assert run_usage(["capacity", "--pool", "OpenAI", "--as", "fixture", "--state-root",
                      str(tmp_path), "--json"]) == 1
    result = capsys.readouterr()
    period, = json.loads(result.out)
    assert (period["used_pct"], period["attribution"], period["steps"]) == (20, "unavailable", None)
    assert "no partial counts" in result.err


# Card #2181, lab ruling post 133579: the folder the link lies in must
# belong to the reader and carry no group/other write bit; history rows
# hold only short labels and readable-or-null resets_at.


def _foreign_folder_owner2181(monkeypatch, folder):
    # Only the FOLDER path reports a foreign uid; the link and the real
    # target stay owned by the runner. geteuid itself is never patched.
    real_stat = os.stat
    foreign = os.geteuid() + 1
    folder_fs = os.fspath(folder)

    def fake_stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if os.fspath(path) == folder_fs:
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev,
                                   st.st_nlink, foreign, st.st_gid,
                                   st.st_size, st.st_atime, st.st_mtime,
                                   st.st_ctime))
        return st

    monkeypatch.setattr(os, "stat", fake_stat)


def _target2181(path, percent=82):
    path.write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": percent,
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    path.chmod(0o644)


def test_2181_foreign_owned_folder_refused_at_snapshot(tmp_path, monkeypatch):
    if os.name != "posix" or not hasattr(os, "geteuid"):
        pytest.skip("folder-ownership check is posix-only")
    from swarph_cli.usage import capacity as capacity2181
    directory = tmp_path / "usage"
    directory.mkdir()
    _tight_folder2181(directory)
    target = tmp_path / "target-2181.json"
    _target2181(target)
    link = directory / "openai.json"
    _link2181(link, str(target))
    _foreign_folder_owner2181(monkeypatch, directory)
    with pytest.raises(ValueError):
        capacity2181._snapshot(link)


@pytest.mark.parametrize("mode", [0o775, 0o757], ids=["group-writable", "other-writable"])
def test_2181_writable_folder_refused(tmp_path, capsys, mode):
    if os.name != "posix":
        pytest.skip("posix folder-mode snapshot rule: product refuses the link off-posix")
    directory = tmp_path / "usage"
    directory.mkdir()
    target = tmp_path / "target-2181.json"
    _target2181(target)
    _link2181(directory / "openai.json", str(target))
    _doc2181(directory, "claude.json")
    directory.chmod(mode)
    try:
        assert _record2181(tmp_path) == 1
        result = capsys.readouterr()
        assert result.out == ""
        assert result.err == "swarph usage record: pools failed: OpenAI\n"
        assert json.loads(_hist2181(tmp_path, "Claude").read_text())["used_pct"] == 42
    finally:
        directory.chmod(0o755)


def test_2181_tight_folder_link_records(tmp_path, capsys):
    if os.name != "posix":
        pytest.skip("posix folder-mode snapshot rule: product refuses the link off-posix")
    directory = tmp_path / "usage"
    directory.mkdir()
    target = tmp_path / "target-2181.json"
    _target2181(target)
    _link2181(directory / "openai.json", str(target))
    directory.chmod(0o750)
    try:
        assert _record2181(tmp_path) == 0
        assert capsys.readouterr().out == "1 readings added\n"
        assert json.loads(_hist2181(tmp_path, "OpenAI").read_text())["used_pct"] == 82
    finally:
        directory.chmod(0o755)


def test_2181_history_holds_no_free_text(tmp_path, capsys):
    # sec-daybreak's three markers: a made-up account label as plan (the @
    # is outside the label rule), made-up message text as a window name
    # (the ! is outside the rule), and a dict with a made-up key as
    # resets_at. A good window in the same snapshot still records.
    directory = tmp_path / "usage"
    directory.mkdir()
    plan_marker = "sec-daybreak-probe@example.com"
    window_marker = "reset the quota please!"
    reset_marker = "secDaybreakResetKey"
    (directory / "openai.json").write_text(json.dumps({
        "provider": "openai", "plan": plan_marker,
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {
            "5h": {"used_percentage": 50, "resets_at": "2026-01-01T05:00:00Z"},
            window_marker: {"used_percentage": 10, "resets_at": "2026-01-01T06:00:00Z"},
            "extra": {"resets_at": {reset_marker: "x"}},
        },
    }))
    assert _record2181(tmp_path) == 0
    raw = _hist2181(tmp_path, "OpenAI").read_text()
    assert plan_marker not in raw
    assert window_marker not in raw
    assert reset_marker not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    by_window = {row["window"]: row for row in rows}
    assert set(by_window) == {"5h", "extra"}
    assert all(row["plan"] == "unknown" for row in rows)
    assert by_window["5h"]["used_pct"] == 50
    assert by_window["5h"]["resets_at"] == "2026-01-01T05:00:00Z"
    assert by_window["extra"]["used_pct"] is None
    assert by_window["extra"]["resets_at"] is None


@pytest.mark.parametrize("name", [
    # Window keys the readers really write; files cited per ruling.
    "5h", "week",  # src/swarph_cli/usage/codex.py WINDOW_NAMES; src/swarph_cli/usage/muse.py
    "rolling", "weekly", "monthly",  # src/swarph_cli/usage/opencode.py WINDOW_NAMES
    "additional", "balance",  # src/swarph_cli/usage/grok.py _windows (weekly covered above)
    "day", "month",  # src/swarph_cli/usage/xai.py read_xai
    "seven_day",  # claude.json pool file (tests/test_1806_usage_plans.py)
    "gemini-weekly",  # google.json quota key (tests/test_1806_usage_plans.py)
    "included", "old-only", "new-only",  # cursor.json pool file (tests/test_1806_usage_plans.py)
])
def test_2181_real_window_names_are_short_labels(name):
    from swarph_cli.usage import capacity as capacity2181
    assert capacity2181._short_label(name) == name


@pytest.mark.parametrize("name", [
    # Plan strings the readers really write; files cited per ruling.
    "Go",  # src/swarph_cli/usage/opencode.py build_document
    "pro", "plus", "ignored-plan",  # src/swarph_cli/usage/codex.py planType (_PLAN_RE)
    "Muse fixture", "Muse Code Power Usage",  # src/swarph_cli/usage/muse.py tier
    "Google fixture",  # google.json plan_tier (tests/test_1806_usage_plans.py)
    "Super", "New plan",  # cursor.json plan (tests/test_1806_usage_plans.py)
    "fixture",  # capacity test fixtures
])
def test_2181_real_plan_names_are_short_labels(name):
    from swarph_cli.usage import capacity as capacity2181
    assert capacity2181._short_label(name) == name


@pytest.mark.parametrize("name", [
    "sec-daybreak-probe@example.com", "reset the quota please!",
    "two\nlines", "", "x" * 65,
], ids=["at-sign", "bang", "newline", "empty", "too-long"])
def test_2181_non_labels_rejected(name):
    from swarph_cli.usage import capacity as capacity2181
    assert capacity2181._short_label(name) is None


def test_2181_no_pct_dict_resets_stores_null(tmp_path):
    directory = tmp_path / "usage"
    directory.mkdir()
    (directory / "openai.json").write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"resets_at": {"madeUp2181": [1, 2]}}},
    }))
    assert _record2181(tmp_path) == 0
    row = json.loads(_hist2181(tmp_path, "OpenAI").read_text())
    assert row["used_pct"] is None
    assert row["resets_at"] is None


def test_2181_directory_snapshot_isolates_neighbors(tmp_path, capsys):
    # Runs everywhere with no posix skip: opening a directory as a file
    # raises OSError on Windows and POSIX alike. The folder pool fails
    # and is named, while the good pools around it still record.
    directory = tmp_path / "usage"
    directory.mkdir()
    _doc2181(directory, "claude.json")
    (directory / "openai.json").mkdir()
    _doc2181(directory, "opencode.json")
    assert _record2181(tmp_path) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "swarph usage record: pools failed: OpenAI\n"
    assert json.loads(_hist2181(tmp_path, "Claude").read_text())["used_pct"] == 42
    assert json.loads(_hist2181(tmp_path, "opencode").read_text())["used_pct"] == 42
    assert not _hist2181(tmp_path, "OpenAI").exists()


def test_2181_nan_pct_without_pct_and_sanitized_resets(tmp_path):
    # NaN is not a usable percentage: the window lands in the
    # without-a-percentage branch, and that branch's resets_at is
    # sanitized like every other row. Python's json round-trips NaN, so
    # the snapshot is built the way the other tests build theirs.
    directory = tmp_path / "usage"
    directory.mkdir()
    marker = "2181-nan-reset-marker"
    (directory / "openai.json").write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:00:00Z",
        "windows": {"5h": {"used_percentage": float("nan"),
                           "resets_at": {"madeUp2181": marker}}},
    }))
    assert _record2181(tmp_path) == 0
    raw = _hist2181(tmp_path, "OpenAI").read_text()
    assert marker not in raw
    row = json.loads(raw)
    assert row["used_pct"] is None
    assert row["resets_at"] is None
    (directory / "openai.json").write_text(json.dumps({
        "provider": "openai", "plan": "fixture",
        "read_at": "2026-01-01T04:30:00Z",
        "windows": {"5h": {"used_percentage": float("nan"),
                           "resets_at": "2026-01-01T05:00:00Z"}},
    }))
    assert _record2181(tmp_path) == 0
    rows = [json.loads(line) for line in _hist2181(tmp_path, "OpenAI").read_text().splitlines()]
    assert rows[-1]["used_pct"] is None
    assert rows[-1]["resets_at"] == "2026-01-01T05:00:00Z"
