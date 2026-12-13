import json
import os
import stat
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
