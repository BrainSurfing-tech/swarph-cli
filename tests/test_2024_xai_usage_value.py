"""card #2024 — the xAI row reports usage value, and a charge only when money moved."""

import json
import os

import pytest

from swarph_cli.commands.usage import run_usage

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX usage snapshot reads")

ZERO_KEY = "00000000-0000-0000-0000-000000000000"
READ_AT = "2026-03-15T12:23:34Z"


def _snapshot(tmp_path, *, remaining, previous, usage):
    directory = tmp_path / "usage"
    directory.mkdir()
    (directory / "xai.json").write_text(json.dumps({
        "provider": "xai-api", "source": "xai management api", "read_at": READ_AT,
        "balance": {"remaining_usd": remaining, "previous_remaining_usd": previous},
        "windows": {
            "day": {"spend_usd": usage},
            "month": {"spend_usd": usage, "resets_at": "2026-04-01T00:00:00Z"},
        },
        "by_key": {ZERO_KEY: {"day_usd": usage, "month_usd": usage}},
    }))


def test_unchanged_balance_and_zero_key_usage_is_not_spend(tmp_path, capsys):
    _snapshot(tmp_path, remaining=7, previous=7, usage=39.48)
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(row for row in json.loads(capsys.readouterr().out)["rows"]
               if row["pool"] == "xAI API" and row["window"] == "day")
    assert day["usage_value_usd"] == 39.48 and day["spend_usd"] == 0
    assert day["unattributed_flag"] is False
    assert run_usage(["show", "--state-root", str(tmp_path)]) == 0
    human = capsys.readouterr().out
    assert "usage value $39.48" in human
    assert "no API key (subscription/CLI)" in human
    assert "UNATTRIBUTED" not in human
    assert "charged" not in human


def test_a_balance_drop_renders_as_charged(tmp_path, capsys):
    _snapshot(tmp_path, remaining=7, previous=10, usage=39.48)
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(row for row in json.loads(capsys.readouterr().out)["rows"]
               if row["pool"] == "xAI API" and row["window"] == "day")
    assert day["usage_value_usd"] == 39.48 and day["spend_usd"] == 3
    assert run_usage(["show", "--state-root", str(tmp_path)]) == 0
    human = capsys.readouterr().out
    assert "usage value $39.48" in human and "charged $3" in human


def test_unmapped_real_key_usage_and_a_balance_drop_raises_unattributed(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    key = "bbbbbbbb-0000-4000-8000-000000000002"
    (directory / "xai.json").write_text(json.dumps({
        "provider": "xai-api", "source": "xai management api", "read_at": READ_AT,
        "balance": {"remaining_usd": 7, "previous_remaining_usd": 10},
        "windows": {
            "day": {"spend_usd": 10},
            "month": {"spend_usd": 10, "resets_at": "2026-04-01T00:00:00Z"},
        },
        "by_key": {key: {"day_usd": 10, "month_usd": 10}},
    }))
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(row for row in json.loads(capsys.readouterr().out)["rows"]
               if row["pool"] == "xAI API" and row["window"] == "day")
    assert day["usage_value_usd"] == 10 and day["spend_usd"] == 3
    assert day["unattributed_usd"] == 10 and day["unattributed_flag"] is True
    assert run_usage(["show", "--state-root", str(tmp_path)]) == 0
    human = capsys.readouterr().out
    assert "UNATTRIBUTED" in human
    assert "usage value $10" in human and "charged $3" in human
    assert f"{key}  $10  unmapped" in human


def test_unmapped_real_key_beside_zero_key_usage_raises_the_flag(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    real_key = "bbbbbbbb-0000-4000-8000-000000000002"
    for real in (2, 5):
        total = 39.48 + real
        (directory / "xai.json").write_text(json.dumps({
            "provider": "xai-api", "source": "xai management api", "read_at": READ_AT,
            "balance": {"remaining_usd": 7, "previous_remaining_usd": 7},
            "windows": {
                "day": {"spend_usd": total},
                "month": {"spend_usd": total, "resets_at": "2026-04-01T00:00:00Z"},
            },
            "by_key": {
                ZERO_KEY: {"day_usd": 39.48, "month_usd": 39.48},
                real_key: {"day_usd": real, "month_usd": real},
            },
        }))
        assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
        day = next(row for row in json.loads(capsys.readouterr().out)["rows"]
                   if row["pool"] == "xAI API" and row["window"] == "day")
        assert day["usage_value_usd"] == total
        assert day["unattributed_usd"] == real and day["unattributed_flag"] is True


def test_a_non_numeric_previous_balance_still_yields_a_row(tmp_path, capsys):
    _snapshot(tmp_path, remaining=7, previous="nope", usage=39.48)
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(row for row in json.loads(capsys.readouterr().out)["rows"]
               if row["pool"] == "xAI API" and row["window"] == "day")
    assert day["usage_value_usd"] == 39.48 and day["spend_usd"] == 0


def test_an_invoice_line_without_an_amount_still_yields_a_row(tmp_path, capsys):
    directory = tmp_path / "usage"
    directory.mkdir()
    (directory / "xai.json").write_text(json.dumps({
        "provider": "xai-api", "source": "xai management api", "read_at": READ_AT,
        "balance": {"remaining_usd": 7, "previous_remaining_usd": 10},
        "invoices": [{}],
        "windows": {
            "day": {"spend_usd": 39.48},
            "month": {"spend_usd": 39.48, "resets_at": "2026-04-01T00:00:00Z"},
        },
        "by_key": {ZERO_KEY: {"day_usd": 39.48, "month_usd": 39.48}},
    }))
    assert run_usage(["show", "--state-root", str(tmp_path), "--json"]) == 0
    day = next(row for row in json.loads(capsys.readouterr().out)["rows"]
               if row["pool"] == "xAI API" and row["window"] == "day")
    assert day["usage_value_usd"] == 39.48 and day["spend_usd"] == 0
