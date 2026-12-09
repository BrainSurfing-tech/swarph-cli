import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from swarph_cli.commands.usage import run_usage


RESET = "2030-01-08T00:00:00Z"

pytestmark = pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="requires no-follow file opens")


def billing():
    return {"read_at": datetime.now(timezone.utc).isoformat(), "config": {
        "creditUsagePercent": 1.0, "billingPeriodEnd": RESET,
        "productUsage": [{"product": "GrokBuild", "usagePercent": 1.0, "ignored": "omit-me"}],
        "additionalUsageLimit": {"state": "STATE_LIMITED", "reached": False,
                                 "limit": {"val": 8400}, "spent": {"val": 169}, "resetsAt": RESET},
        "prepaidBalance": {"val": 700}, "ignored": "omit-me"}}


def ingest(root, data):
    directory = root / "usage-export"
    directory.mkdir(exist_ok=True)
    (directory / "grok-billing.json").write_text(json.dumps(data))
    return run_usage(["read-grok", "--state-root", str(root)])


def rows(root, capsys):
    capsys.readouterr()
    assert run_usage(["show", "--state-root", str(root), "--json"]) == 0
    return {r["window"]: r for r in json.loads(capsys.readouterr().out)["rows"]
            if r["pool"] == "Grok subscription"}


def test_local_export_reaches_all_three_usage_windows(tmp_path, capsys):
    assert ingest(tmp_path, billing()) == 0
    result = rows(tmp_path, capsys)
    assert result["weekly"]["used_pct"] == 1
    assert result["weekly"]["products"] == [{"product": "GrokBuild", "usagePercent": 1.0}]
    assert result["weekly"]["resets_at"] == RESET
    assert result["additional"]["spent_usd"] == 1.69
    assert result["additional"]["limit_usd"] == 84
    assert result["additional"]["reached"] is False
    assert result["additional"]["state"] == "STATE_LIMITED"
    assert result["balance"]["balance_usd"] == 7
    assert "omit-me" not in str(result)
    assert run_usage(["show", "--state-root", str(tmp_path)]) == 0
    table = capsys.readouterr().out
    assert all(v in table for v in ("1.0%", "$1.69", "$84", "$7", "STATE_LIMITED"))


@pytest.mark.parametrize("name", ["key", "token", "access_token", "refresh_token", "user_id"])
@pytest.mark.parametrize("nested", [False, True])
def test_forbidden_fields_never_reach_a_snapshot_or_display(tmp_path, capsys, caplog, name, nested):
    good = billing()
    assert ingest(tmp_path, good) == 0
    snapshot = tmp_path / "usage" / "grok.json"
    before = snapshot.read_bytes()
    bad = billing()
    private = {name: "fixture-private-marker"}
    bad.update({"unknown": [{"nested": private}]} if nested else private)
    assert ingest(tmp_path, bad) != 0
    assert snapshot.read_bytes() == before
    captured = capsys.readouterr()
    assert "fixture-private-marker" not in captured.err + captured.out + caplog.text
    assert "fixture-private-marker" not in str(rows(tmp_path, capsys))


@pytest.mark.parametrize("prior", [False, True])
def test_producer_error_keeps_good_values_not_error_text(tmp_path, capsys, prior):
    good = billing()
    if prior:
        assert ingest(tmp_path, good) == 0
    assert ingest(tmp_path, {"read_at": billing()["read_at"], "error": "private-producer-message"}) == 0
    result = rows(tmp_path, capsys)
    assert set(result) == {"weekly", "additional", "balance"}
    assert all(r["stale"] and r["reason"] == "producer error" for r in result.values())
    assert result["weekly"]["used_pct"] == (1 if prior else None)
    assert result["weekly"]["read_at"] == (good["read_at"] if prior else None)
    assert "private-producer-message" not in str(result)


def test_age_and_regressed_export(tmp_path, capsys, monkeypatch):
    now = datetime.now(timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr("swarph_cli.commands.usage.datetime", Clock)
    good = billing()
    good["read_at"] = (now - timedelta(hours=2)).isoformat()
    assert ingest(tmp_path, good) == 0
    assert not rows(tmp_path, capsys)["weekly"]["stale"]
    now += timedelta(seconds=1)
    older = billing()
    older["read_at"] = (now - timedelta(hours=4)).isoformat()
    older["config"]["creditUsagePercent"] = 99
    assert ingest(tmp_path, older) == 0
    row = rows(tmp_path, capsys)["weekly"]
    assert row["stale"] and row["reason"] == "reading older than 2 hours"
    assert row["used_pct"] == 1 and row["read_at"] == good["read_at"]


@pytest.mark.parametrize("section,field,value", [
    ("config", "creditUsagePercent", True), ("config", "creditUsagePercent", float("nan")),
    ("config", "productUsage", {}), ("config", "productUsage", [{"product": "GrokBuild"}]),
    ("config", "prepaidBalance", {"val": 1.5}), ("config", "billingPeriodEnd", "2030-01-08"),
    pytest.param("config", "prepaidBalance", {"val": "700"}, id="string-cents-prepaid"),
    pytest.param("additionalUsageLimit", "spent", {"val": "169"}, id="string-cents-spent"),
    pytest.param("additionalUsageLimit", "limit", {"val": "8400"}, id="string-cents-limit"),
    ("config", "billingPeriodStart", "not a time"),
    ("additionalUsageLimit", "spent", {"val": True}), ("additionalUsageLimit", "reached", 1),
    ("top", "read_at", None), ("top", "error", {}),
])
def test_invalid_field_does_not_replace_good_reading(tmp_path, section, field, value):
    good = billing()
    assert ingest(tmp_path, good) == 0
    snapshot = tmp_path / "usage" / "grok.json"
    before = snapshot.read_bytes()
    parent = good if section == "top" else good["config"]
    if section == "additionalUsageLimit":
        parent = parent[section]
    parent[field] = value
    assert ingest(tmp_path, good) != 0
    assert snapshot.read_bytes() == before


def test_custom_input_refuses_unsafe_or_oversized_files(tmp_path):
    source = tmp_path / "export"
    source.write_text(json.dumps(billing()))
    link = tmp_path / "link"
    link.symlink_to(source)
    def run(path):
        return run_usage(["read-grok", "--state-root", str(tmp_path), "--export-file", str(path)])
    assert run(source) == 0
    assert run(link) != 0
    assert run(tmp_path) != 0
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe"
        os.mkfifo(fifo)
        assert run(fifo) != 0
    source.write_bytes(b" " * (2 * 1024 * 1024) + json.dumps(billing()).encode())
    assert run(source) != 0


def test_raw_export_is_never_used_as_a_generic_pool(tmp_path, capsys):
    doc = billing()
    doc.update(provider="muse", windows={"fake-window": {"used_percentage": 95}})
    doc["ignored"] = [{"user_id": "private-marker"}]
    assert ingest(tmp_path, doc) != 0
    usage = tmp_path / "usage"
    usage.mkdir(exist_ok=True)
    (usage / "grok-billing.json").write_text(json.dumps(doc))
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    output = capsys.readouterr().out
    assert "private-marker" not in output and "fake-window" not in output
