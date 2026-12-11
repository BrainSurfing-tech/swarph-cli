"""xAI spend from documented responses; no sockets or actual credentials."""

import http.client
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from swarph_cli.commands.usage import run_usage

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX key-file ownership and flock")

TEAM = "ea6f62e7-6161-4143-977c-dd49418db270"
MARKER = "test_billing_credential_marker"
KEY_A = "aaaaaaaa-0000-4000-8000-000000000001"
KEY_B = "bbbbbbbb-0000-4000-8000-000000000002"
READ_AT = "2026-03-15T12:23:34Z"
POINTS = {
    "timeSeries": [{"dataPoints": [
        {"timestamp": "2026-03-01T00:00:00Z", "values": [3.25]},
        {"timestamp": "2026-03-15T00:00:00Z", "values": [8.75]},
    ]}],
    "limitReached": False,
}
BY_KEY = {
    "timeSeries": [
        {"group": [KEY_A], "groupLabels": [MARKER], "dataPoints": [
            {"timestamp": "2026-03-01T00:00:00Z", "values": [2]},
            {"timestamp": "2026-03-15T00:00:00Z", "values": [6]},
        ]},
        {"group": [KEY_B], "groupLabels": [MARKER], "dataPoints": [
            {"timestamp": "2026-03-01T00:00:00Z", "values": [1.25]},
            {"timestamp": "2026-03-15T00:00:00Z", "values": [2.75]},
        ]},
    ],
    "limitReached": False,
}


class FrozenTime(datetime):
    @classmethod
    def now(cls, tz=None):
        fixed = datetime(2026, 3, 15, 12, 23, 34, tzinfo=timezone.utc)
        return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "fake-billing.key"
    path.write_text(MARKER + "\n")
    path.chmod(0o600)
    return path


def _read(tmp_path, key_file, *, team=TEAM):
    args = ["read-xai", "--state-root", str(tmp_path)]
    if key_file is not None:
        args += ["--key-file", str(key_file)]
    if team is not None:
        args += ["--team-id", team]
    return run_usage(args)


@pytest.fixture
def xai_http(monkeypatch):
    requests = []
    responses = [(200, POINTS), (200, BY_KEY),
                 (200, {"total": {"val": "-1725"}, "changes": [{"memo": MARKER}]})]

    class Response:
        reason = MARKER

        def __init__(self, status, payload):
            self.status = status
            self.payload = payload

        def read(self, size):
            return json.dumps(self.payload).encode()[:size]

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "management-api.x.ai" and 0 < timeout <= 20

        def request(self, method, path, body=None, headers=None):
            assert headers["Authorization"] == "Bearer " + MARKER
            requests.append((method, path, json.loads(body) if body else None))

        def getresponse(self):
            return Response(*responses.pop(0))

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    # Patch the source clock at the process boundary, not the data converter.
    from swarph_cli.commands import usage
    monkeypatch.setattr(usage, "datetime", FrozenTime)
    return requests, responses


def test_read_xai_writes_only_the_documented_snapshot(tmp_path, key_file, xai_http, capsys, caplog):
    requests, _ = xai_http
    assert _read(tmp_path, key_file) == 0
    path = tmp_path / "usage/xai.json"
    assert json.loads(path.read_bytes()) == {
        "provider": "xai-api", "source": "xai management api", "read_at": READ_AT,
        "balance": {"remaining_usd": 17.25},
        "windows": {
            "day": {"spend_usd": 8.75},
            "month": {"spend_usd": 12, "resets_at": "2026-04-01T00:00:00Z"},
        },
        "by_key": {KEY_A: {"day_usd": 6, "month_usd": 8},
                   KEY_B: {"day_usd": 2.75, "month_usd": 4}},
    }
    assert requests == [
        ("POST", f"/v1/billing/teams/{TEAM}/usage", {"analyticsRequest": {
            "timeRange": {"startTime": "2026-03-01 00:00:00", "endTime": "2026-03-15 12:23:34",
                          "timezone": "Etc/GMT"},
            "timeUnit": "TIME_UNIT_DAY", "values": [{"name": "usd", "aggregation": "AGGREGATION_SUM"}],
            "groupBy": [], "filters": [],
        }}),
        ("POST", f"/v1/billing/teams/{TEAM}/usage", {"analyticsRequest": {
            "timeRange": {"startTime": "2026-03-01 00:00:00", "endTime": "2026-03-15 12:23:34",
                          "timezone": "Etc/GMT"},
            "timeUnit": "TIME_UNIT_DAY", "values": [{"name": "usd", "aggregation": "AGGREGATION_SUM"}],
            "groupBy": ["api_key_id"], "filters": [],
        }}),
        ("GET", f"/v1/billing/teams/{TEAM}/prepaid/balance", None),
    ]
    assert path.stat().st_mode & 0o777 == 0o600
    capture = capsys.readouterr()
    assert MARKER not in capture.out + capture.err + caplog.text + path.read_text()


def test_reader_refuses_world_readable_or_missing_key_and_missing_team(tmp_path, key_file, xai_http, capsys):
    requests, _ = xai_http
    key_file.chmod(0o644)
    assert _read(tmp_path, key_file) != 0
    assert "0600" in capsys.readouterr().err
    key_file.chmod(0o600)
    assert _read(tmp_path, key_file, team=None) != 0
    assert _read(tmp_path, None) != 0
    assert _read(tmp_path, key_file.with_name("absent")) != 0
    alias = key_file.with_name("alias")
    alias.symlink_to(key_file)
    assert _read(tmp_path, alias) != 0
    assert not requests and not (tmp_path / "usage/xai.json").exists()


@pytest.mark.parametrize("status", [401, 500, 302])
@pytest.mark.parametrize("failure_index", [1, 2])
def test_http_error_is_secret_free_and_keeps_previous_snapshot(
    tmp_path, key_file, xai_http, capsys, caplog, status, failure_index,
):
    requests, responses = xai_http
    usage = tmp_path / "usage"
    usage.mkdir()
    path = usage / "xai.json"
    path.write_bytes(b"previous byte-for-byte")
    responses[failure_index] = status, {"error": MARKER}
    assert _read(tmp_path, key_file) == 1
    capture = capsys.readouterr()
    assert f"HTTP {status}" in capture.err
    assert MARKER not in capture.out + capture.err + caplog.text + path.read_text()
    assert len(requests) == failure_index + 1  # Neither retry nor redirect.
    assert path.read_bytes() == b"previous byte-for-byte"
    assert list(usage.iterdir()) == [path]


def test_snapshot_is_replaced_not_overwritten(tmp_path, key_file, xai_http):
    usage = tmp_path / "usage"
    usage.mkdir()
    path = usage / "xai.json"
    path.write_bytes(b"old")
    with path.open("rb") as preexisting_reader:
        assert _read(tmp_path, key_file) == 0
        assert preexisting_reader.read() == b"old"
        assert json.loads(path.read_bytes())["read_at"] == READ_AT


def test_truncated_analytics_never_becomes_account_truth(tmp_path, key_file, xai_http, capsys):
    requests, responses = xai_http
    usage = tmp_path / "usage"
    usage.mkdir()
    path = usage / "xai.json"
    path.write_bytes(b"previous")
    responses[0] = 200, {**POINTS, "limitReached": True}
    assert _read(tmp_path, key_file) == 1
    assert MARKER not in capsys.readouterr().err
    assert len(requests) == 1 and path.read_bytes() == b"previous"


def test_replace_failure_never_erases_previous_snapshot(tmp_path, key_file, xai_http, monkeypatch, capsys):
    usage = tmp_path / "usage"
    usage.mkdir()
    path = usage / "xai.json"
    path.write_bytes(b"old")

    def fail(source, target):
        assert os.path.dirname(source) == str(usage) and target == path and source != str(target)
        assert path.read_bytes() == b"old"
        raise OSError(MARKER)

    monkeypatch.setattr(os, "replace", fail)
    assert _read(tmp_path, key_file) == 1
    assert MARKER not in capsys.readouterr().err
    assert path.read_bytes() == b"old"
    assert list(usage.iterdir()) == [path]


def _report_args(tmp_path, cell, cost):
    return ["report-run", "--state-root", str(tmp_path), "--provider", "xai-api",
            "--cell", cell, "--model", "grok-test", "--input-tokens", "101",
            "--output-tokens", "92", "--cost-usd", cost]


@pytest.mark.parametrize(("truth", "reported", "gap", "flag"), [
    (4, "3", 1, False), (4, "2.9999", 1.0001, True),
    (10, "8", 2, False), (10, "7.9999", 2.0001, True),
])
def test_truth_and_attribution_share_a_cutoff_with_strict_daily_threshold(
    tmp_path, xai_http, monkeypatch, capsys, truth, reported, gap, flag,
):
    from swarph_cli.commands import usage

    class RunTime(FrozenTime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz).replace(hour=11)

    directory = tmp_path / "usage"
    directory.mkdir()
    (directory / "xai.json").write_text(json.dumps({
        "provider": "xai-api", "source": "xai management api", "read_at": READ_AT,
        "balance": {"remaining_usd": None},
        "windows": {
            "day": {"spend_usd": truth},
            "month": {"spend_usd": truth + 3, "resets_at": "2026-04-01T00:00:00Z"},
        },
        # Only the mapped key counts as attribution, not the unknown key or
        # any amounts in the historical caller-reported ledger.
        "by_key": {
            KEY_A: {"day_usd": float(reported), "month_usd": float(reported) + 3},
            KEY_B: {"day_usd": gap, "month_usd": gap},
        },
    }))
    mapping = directory / "xai-key-map.json"
    mapping.write_text(json.dumps({KEY_A: "gridiron"}))
    mapping.chmod(0o600)
    with monkeypatch.context() as patch:
        patch.setattr(usage, "datetime", RunTime)
        assert run_usage(_report_args(tmp_path, "gridiron", reported)) == 0
    ledger = directory / "xai-runs.jsonl"
    row, = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert row == {"timestamp": "2026-03-15T11:23:34Z", "provider": "xai-api", "cell": "gridiron",
                   "model": "grok-test", "input_tokens": 101, "output_tokens": 92,
                   "cost_usd": float(reported)}
    with ledger.open("a") as out:
        for when in ["2026-02-28T23:59:59Z", "2026-03-02T00:00:00Z", READ_AT, "2026-03-15T13:00:00Z"]:
            out.write(json.dumps({**row, "timestamp": when, "cost_usd": 3}) + "\n")
        out.write(json.dumps({**row, "cost_usd": 100}) + "\n")
    assert run_usage(["--state-root", str(tmp_path), "--json"]) == 0
    rows = {r["window"]: r for r in json.loads(capsys.readouterr().out)["rows"] if r["pool"] == "xAI API"}
    for window, offset in [("day", 0), ("month", 3)]:
        r = rows[window]
        assert (r["usage_value_usd"], r["spend_usd"], r["attributed_usd"], r["unattributed_usd"]) == (
            truth + offset, 0, float(reported) + offset, gap)
        assert flag in (True, False) and r["unattributed_flag"] is False
    assert run_usage(["show", "--state-root", str(tmp_path)]) == 0
    human = capsys.readouterr().out
    assert "usage value $" in human and "attributed $" in human and "unattributed $" in human
    assert "UNATTRIBUTED" not in human


def test_by_key_rendering_keeps_truth_and_counts_unmapped_spend(tmp_path, key_file, xai_http, capsys, caplog):
    assert _read(tmp_path, key_file) == 0
    directory = tmp_path / "usage"
    mapping = directory / "xai-key-map.json"
    mapping.write_text(json.dumps({KEY_A: "gridiron"}))
    mapping.chmod(0o600)
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    output = capsys.readouterr()
    rows = {r["window"]: r for r in json.loads(output.out)["rows"] if r["pool"] == "xAI API"}
    daily = rows["day"]
    assert daily["usage_value_usd"] == 8.75 and daily["spend_usd"] == 0 and daily["attributed_usd"] == 6
    assert daily["unattributed_usd"] == 2.75 and daily["unattributed_flag"] is False
    assert rows["month"]["unattributed_usd"] == 4
    assert daily["key_attribution_available"]
    assert daily["top_keys"] == [
        {"key_id": KEY_A, "cell": "gridiron", "spend_usd": 6},
        {"key_id": KEY_B, "cell": None, "spend_usd": 2.75},
    ]
    assert run_usage(["show", "--state-root", str(tmp_path)]) == 0
    human = capsys.readouterr()
    assert f"{KEY_A}  $6  gridiron" in human.out
    assert f"{KEY_B}  $2.75  unmapped" in human.out
    assert MARKER not in output.out + output.err + human.out + human.err + caplog.text
    assert all(MARKER not in path.read_text() for path in directory.iterdir() if path.is_file())


@pytest.mark.parametrize("invalid", ["truncated", "invalid_id", "duplicate", "over_count"])
def test_grouping_failure_keeps_previous_snapshot(tmp_path, key_file, xai_http, capsys, invalid):
    import copy
    _, responses = xai_http
    data = copy.deepcopy(BY_KEY)
    if invalid == "truncated":
        data["limitReached"] = True
    elif invalid == "invalid_id":
        data["timeSeries"][0]["group"] = [MARKER]
    elif invalid == "duplicate":
        data["timeSeries"][1]["group"] = [KEY_A]
    else:
        data["timeSeries"][0]["dataPoints"][1]["values"] = [1000]
    responses[1] = (200, data)
    directory = tmp_path / "usage"
    directory.mkdir()
    snapshot = directory / "xai.json"
    snapshot.write_text("previous")
    assert _read(tmp_path, key_file) == 1
    assert MARKER not in capsys.readouterr().err
    assert snapshot.read_text() == "previous"


def test_unknown_group_and_missing_map_keep_truth_unattributed(tmp_path, key_file, xai_http, capsys):
    import copy
    _, responses = xai_http
    data = copy.deepcopy(BY_KEY)
    data["timeSeries"][1]["group"] = [""]
    responses[1] = (200, data)
    assert _read(tmp_path, key_file) == 0
    directory = tmp_path / "usage"
    snapshot = json.loads((directory / "xai.json").read_bytes())
    assert list(snapshot["by_key"]) == [KEY_A]
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(v for v in json.loads(capsys.readouterr().out)["rows"]
               if v["pool"] == "xAI API" and v["window"] == "day")
    assert day["usage_value_usd"] == 8.75 and day["spend_usd"] == 0 and day["attributed_usd"] == 0
    assert day["unattributed_usd"] == 8.75 and day["unattributed_flag"] is False


def test_bad_mapping_is_not_echoed_and_cannot_fabricate_attribution(tmp_path, key_file, xai_http, capsys):
    assert _read(tmp_path, key_file) == 0
    mapping = tmp_path / "usage/xai-key-map.json"
    mapping.write_text(json.dumps({KEY_A: MARKER}))
    mapping.chmod(0o600)
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    output = capsys.readouterr()
    assert MARKER not in output.out + output.err
    day = next(v for v in json.loads(output.out)["rows"] if v["pool"] == "xAI API" and v["window"] == "day")
    assert not day["key_attribution_available"] and day["attributed_usd"] is None


def test_display_top_ten_does_not_limit_accounting(tmp_path, key_file, xai_http, capsys):
    _, responses = xai_http
    ids = [f"cccccccc-0000-4000-8000-{index:012d}" for index in range(1, 12)]
    responses[0] = (200, {"timeSeries": [{"dataPoints": [
        {"timestamp": "2026-03-15T00:00:00Z", "values": [66]},
    ]}], "limitReached": False})
    responses[1] = (200, {"timeSeries": [
        {"group": [key_id], "dataPoints": [
            {"timestamp": "2026-03-15T00:00:00Z", "values": [index]},
        ]}
        for index, key_id in enumerate(ids, 1)
    ], "limitReached": False})
    assert _read(tmp_path, key_file) == 0
    mapping = tmp_path / "usage/xai-key-map.json"
    mapping.write_text(json.dumps({ids[0]: "gridiron"}))
    mapping.chmod(0o600)
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(v for v in json.loads(capsys.readouterr().out)["rows"]
               if v["pool"] == "xAI API" and v["window"] == "day")
    assert day["attributed_usd"] == 1 and day["unattributed_usd"] == 65
    assert [row["key_id"] for row in day["top_keys"]] == list(reversed(ids[1:]))


def test_legacy_snapshot_does_not_substitute_caller_ledger(tmp_path, key_file, xai_http, capsys):
    assert _read(tmp_path, key_file) == 0
    path = tmp_path / "usage/xai.json"
    snapshot = json.loads(path.read_bytes())
    del snapshot["by_key"]
    path.write_text(json.dumps(snapshot))
    assert run_usage(_report_args(tmp_path, "gridiron", "100")) == 0
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(v for v in json.loads(capsys.readouterr().out)["rows"]
               if v["pool"] == "xAI API" and v["window"] == "day")
    assert not day["key_attribution_available"]
    assert day["usage_value_usd"] == 8.75 and day["spend_usd"] == 0 and day["unattributed_usd"] is None


def test_report_run_writers_serialize_under_the_file_lock(tmp_path):
    import fcntl
    usage = tmp_path / "usage"
    usage.mkdir()
    ledger = usage / "xai-runs.jsonl"
    ledger.touch(mode=0o600)
    wrapper = ("import sys; from swarph_cli.commands.usage import run_usage; "
               "print('ready', flush=True); sys.exit(run_usage(sys.argv[1:]))")
    with ledger.open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        children = [
            subprocess.Popen([sys.executable, "-c", wrapper, *_report_args(tmp_path, cell, "0.3")],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for cell in ("gridiron", "grok-bot")
        ]
        try:
            for child in children:
                assert child.stdout.readline().strip() == "ready"
            for child in children:
                with pytest.raises(subprocess.TimeoutExpired):
                    child.wait(timeout=0.25)
            assert not ledger.read_bytes()
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            results = [child.communicate(timeout=10) for child in children]
    assert all(child.returncode == 0 for child in children), results
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(rows) == 2 and {row["cell"] for row in rows} == {"gridiron", "grok-bot"}
    assert all(row["cost_usd"] == 0.3 for row in rows)
    assert ledger.stat().st_mode & 0o777 == 0o600
