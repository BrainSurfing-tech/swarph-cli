"""CLI behavior for producer attribution, plan boundaries, and the sync writes."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from swarph_cli.commands.usage import run_usage


def _write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")


def _show(root, capsys, *, as_json=False):
    assert run_usage(["show", "--state-root", str(root), *(["--json"] if as_json else [])]) == 0
    return capsys.readouterr().out


def test_plan_change_marks_the_pool_and_never_mixes_burn(tmp_path, capsys):
    path = tmp_path / "usage" / "cursor.json"
    _write(path.parent / ".pools.local.json", {"pools": [
        {"pool": "Cursor+SuperGrok", "files": ["cursor.json"]}]})

    def reading(hour, plan_key, plan, windows):
        _write(path, {
            "provider": "cursor+xai-supergrok", "source": "fixture",
            "read_at": f"2026-01-05T{hour}:00:00Z", plan_key: plan,
            "windows": {name: {"used_percentage": amount} for name, amount in windows.items()},
        })

    def cursor_rows():
        return {row["window"]: row for row in json.loads(_show(tmp_path, capsys, as_json=True))["rows"]
                if row["pool"] == "Cursor+SuperGrok"}

    reading("00", "plan", "Super", {"included": 10, "old-only": 5})
    assert cursor_rows()["included"]["plan"] == "Super"
    reading("01", "plan", "Super", {"included": 20, "old-only": 7})
    assert cursor_rows()["included"]["burn_per_h"] == 10

    reading("02", "tier", "New plan", {"included": 30, "new-only": 50})
    assert "PLAN-CHANGED" in _show(tmp_path, capsys)
    rows = cursor_rows()  # Re-show preserves the mark.
    assert set(rows) == {"included", "new-only"}
    for row in rows.values():
        assert row["plan"] == "New plan"
        assert row["plan_changed"] is True
        assert row["burn_per_h"] is None

    reading("03", "plan", "New plan", {"included": 32, "old-only": 10, "new-only": 53})
    rows = cursor_rows()
    assert not any(row["plan_changed"] for row in rows.values())
    assert rows["included"]["burn_per_h"] == 2
    assert rows["new-only"]["burn_per_h"] == 3
    assert rows["old-only"]["burn_per_h"] is None  # Last observation was on Super.


def test_show_names_producers_even_when_a_reading_is_missing(tmp_path, capsys):
    _write(tmp_path / "usage" / "muse.json", {
        "provider": "muse", "read_at": "2026-01-05T00:00:00Z", "tier": "Muse fixture",
        "windows": {"week": {"used_percentage": 80}},
    })
    listing = _show(tmp_path, capsys)
    grok = next(line for line in listing.splitlines() if line.startswith("Grok subscription"))
    muse = next(line for line in listing.splitlines() if line.startswith("Muse"))
    assert "local Grok billing export" in grok and "missing" in grok
    assert "swarph usage sync" in muse and "hourly at :13" in muse
    assert "NO LIVE PRODUCER" not in muse
    for producer in ("lab statusline", "~/.gemini/antigravity-cli/statusline.sh", "usage sync"):
        assert producer in listing
    rows = {row["pool"]: row for row in json.loads(_show(tmp_path, capsys, as_json=True))["rows"]}
    assert rows["Antigravity"]["producer"] == "~/.gemini/antigravity-cli/statusline.sh"
    assert rows["OpenAI"]["producer"] == "usage sync"
    assert rows["opencode"]["producer"] == "opencode-usage.timer, read at show"
    assert rows["Claude"]["producer"] == "lab statusline"
    assert rows["Muse"]["producer"] == "swarph usage sync"
    assert rows["Muse"]["producer_live"] is True
    assert rows["Grok subscription"]["producer"] == "local Grok billing export"
    assert rows["Grok subscription"]["stale_after_hours"] == 2
    assert rows["Muse"]["plan"] == "Muse fixture"


def test_legacy_claude_plan_stays_unknown(tmp_path, capsys):
    path = tmp_path / "usage" / "claude.json"
    for hour, amount in ((0, 5), (1, 10)):
        _write(path, {
            "provider": "anthropic-claude",
            "read_at": f"2026-01-05T0{hour}:00:00Z",
            "windows": {"seven_day": {"used_percentage": amount}},
        })
        listing = json.loads(_show(tmp_path, capsys, as_json=True))
        claude = next(row for row in listing["rows"] if row["pool"] == "Claude")
        assert claude["plan"] is None
        assert not claude["plan_changed"]
    assert claude["burn_per_h"] == 5


@pytest.mark.parametrize(("age_hours", "stale"), [(5, False), (6, False), (7, True)])
def test_muse_uses_sync_cadence(tmp_path, capsys, monkeypatch, age_hours, stale):
    now = datetime(2026, 11, 29, 7, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr("swarph_cli.commands.usage.datetime", Clock)
    for name, path, hours in (
        ("muse", "muse.json", age_hours),
        ("openai", "openai.json", 7),
        ("anthropic-claude", "claude.json", 7),
        ("google-antigravity", "google.json", 7),
        ("opencode", "opencode.json", 7),
    ):
        _write(tmp_path / "usage" / path, {
            "provider": name, "read_at": (now - timedelta(hours=hours)).isoformat(),
            "windows": {"week": {"used_percentage": 50}},
        })
    rows = {row["pool"]: row for row in json.loads(_show(tmp_path, capsys, as_json=True))["rows"]}
    assert rows["Muse"]["stale"] is stale
    assert rows["Muse"]["stale_after_hours"] == 6
    for pool in ("OpenAI", "opencode", "Claude", "Antigravity"):
        assert rows[pool]["stale"]
        assert rows[pool]["stale_after_hours"] == 6


def test_sync_preserves_statusline_and_absent_muse(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("site.getuserbase", lambda: str(tmp_path))
    usage = tmp_path / "usage"
    google = usage / "google.json"
    _write(google, {
        "read_at": "2026-01-05T00:00:00Z", "plan_tier": "Google fixture",
        "quota": {"gemini-weekly": {"remaining_fraction": 0.5}},
    })
    muse = usage / "muse.json"
    _write(muse, {
        "read_at": "2026-01-05T00:00:00Z", "tier": "Muse fixture",
        "windows": {"week": {"used_percentage": 50}},
    })
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (google, muse)}
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "rollout-fixture.jsonl").write_text(json.dumps({
        "type": "event_msg", "timestamp": "2026-01-05T00:00:00Z",
        "payload": {"type": "token_count", "rate_limits": {
            "plan_type": "pro", "primary": {
                "used_percent": 20, "window_minutes": 10080, "resets_at": 1795618145,
            },
        }},
    }) + "\n", encoding="utf-8")
    timer = tmp_path / "timer.json"
    _write(timer, {
        "read_at": "2026-01-05T01:00:00Z", "response": {"usage": {
            "weekly": {"status": "ok", "percent": 25, "resetsAt": "2026-01-06T00:00:00Z"},
        }},
    })
    assert run_usage(["sync", "--state-root", str(tmp_path), "--codex-sessions", str(sessions),
                      "--opencode-file", str(timer)]) == 0
    capsys.readouterr()
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (google, muse)} == before
    openai = json.loads((usage / "openai.json").read_text(encoding="utf-8"))
    opencode = json.loads((usage / "opencode.json").read_text(encoding="utf-8"))
    assert (openai["plan"], openai["read_at"]) == ("pro", "2026-01-05T00:00:00Z")
    assert (opencode["plan"], opencode["read_at"]) == ("Go", "2026-01-05T01:00:00Z")
    listing = json.loads(_show(tmp_path, capsys, as_json=True))
    assert next(row for row in listing["rows"] if row["pool"] == "Antigravity")["plan"] == "Google fixture"
