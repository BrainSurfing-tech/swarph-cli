"""Card #2042: a codex subscription arm runs under launch-count caps only.

Same rule as the claude arm in PR 869. --max-usd, --max-usd-per-arm and
--max-tokens (any value, alone or with a call cap) keep the arm out of
preflight and out of run_pack. The default --max-codex-calls 56 path stays.
"""
import json

import pytest

from swarph_cli.bench.backends import HttpBackend, SubscriptionBackend
from swarph_cli.bench.runner import ModelSpec, preflight, run_pack


@pytest.fixture(autouse=True)
def _cli_resolution_ignores_the_host_path(monkeypatch):
    """A Windows npm shim on PATH must not change these cap checks."""
    import swarph_cli.bench.runner as runner
    from swarph_cli.commands import bench as bench_cmd

    def which(name):
        if name in ("codex", "claude"):
            return rf"C:\fake\{name}.exe"
        return None

    monkeypatch.setattr(runner.shutil, "which", which)
    monkeypatch.setattr(bench_cmd.shutil, "which", which)

_CODEX = ModelSpec("codex-model", "codex")
_SPEND = [
    {"max_usd": 0},
    {"max_usd": 5},
    {"max_usd_per_arm": 0},
    {"max_usd_per_arm": 2},
    {"max_tokens": 1},
    {"max_tokens": 1000},
    {"max_usd": 0, "max_calls": 5},
    {"max_usd": 1, "max_codex_calls": 2},
    {"max_tokens": 1, "max_codex_calls": 1},
    {"max_usd_per_arm": 0, "max_calls": 3, "max_codex_calls": 4},
]


def _pack(n):
    return {"theme": "launches", "system": "Return YES", "tasks": [
        {"id": f"item-{i}", "type": "categorical", "expected": "YES", "prompt": f"q{i}"}
        for i in range(n)]}


def _codex(launches):
    return SubscriptionBackend(call_fn=lambda *args: launches.append(args) or "YES")


def _no_sleep(seconds):
    raise AssertionError(f"a subscription arm slept {seconds}s for a bench retry")


def _metered(sent):
    def transport(_endpoint, _headers, body):
        sent.append(json.loads(body))
        raw = json.dumps({
            "choices": [{"message": {"content": "YES"}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 1, "total_tokens": 9},
        }).encode()
        return (200, "OK", raw)

    return HttpBackend(
        name="flash", kind="semantic", base_url="https://api.deepseek.com",
        path="/chat/completions", model="deepseek-flash", max_output_tokens=32,
        transport=transport,
    )


@pytest.mark.parametrize("caps", [{}, {"max_calls": 5}, {"max_codex_calls": 2}])
def test_launch_count_caps_and_the_default_ceiling_admit_codex(caps):
    launches = []
    result = run_pack([_CODEX], _pack(3), {"codex": _codex(launches)}, sleeper=_no_sleep, **caps)
    ceiling = caps.get("max_codex_calls", 56)
    if "max_calls" in caps:
        ceiling = min(ceiling, caps["max_calls"])
    expect = min(3, ceiling)
    assert len(launches) == expect
    rows = result["detail"]["codex-model"]
    assert [r["not_run"] for r in rows[:expect]] == [None] * expect
    if expect < 3:
        assert rows[-1]["not_run"] == "call_cap"
    assert result["admission"]["subscription_attempts_by_cli"]["codex"] == expect


@pytest.mark.parametrize("caps", _SPEND)
def test_a_spend_or_token_cap_makes_no_codex_launch(caps):
    launches = []
    result = run_pack([_CODEX], _pack(2), {"codex": _codex(launches)}, sleeper=_no_sleep, **caps)
    assert launches == []
    assert [r["not_run"] for r in result["detail"]["codex-model"]] == ["launch_cap_only"] * 2
    assert result["admission"]["subscription_attempts_by_cli"]["codex"] == 0


@pytest.mark.parametrize("caps", _SPEND)
def test_preflight_skips_a_codex_arm_under_a_spend_or_token_cap(caps):
    # preflight sees the spend flags. The codex ceiling is a run_pack argument.
    flags = {key: value for key, value in caps.items() if key != "max_codex_calls"}
    runnable, warnings = preflight([_CODEX], {"codex": _codex([])}, pack=_pack(1), **flags)
    assert runnable == []
    assert "only under launch-count caps" in warnings[0]
    assert "--max-codex-calls" in warnings[0]


def test_preflight_keeps_codex_under_a_launch_cap_and_on_the_default_path():
    backend = {"codex": _codex([])}
    for max_calls in (None, 4):
        runnable, warnings = preflight([_CODEX], backend, pack=_pack(1), max_calls=max_calls)
        assert runnable == [_CODEX] and warnings == []


def test_a_spend_cap_runs_a_metered_arm_and_skips_codex():
    launches, sent = [], []
    specs = [ModelSpec("flash", "provider", arm=_metered(sent)), _CODEX]
    result = run_pack(specs, _pack(2), {"codex": _codex(launches)}, max_usd=1, max_calls=10,
                      sleeper=_no_sleep)
    assert launches == []
    assert len(sent) == 2
    assert [r["not_run"] for r in result["detail"]["codex-model"]] == ["launch_cap_only"] * 2
    assert [r["not_run"] for r in result["detail"]["flash"]] == [None, None]
    runnable, warnings = preflight(specs, {"codex": _codex([])}, pack=_pack(2), max_usd=1)
    assert [s.label for s in runnable] == ["flash"]
    assert any("codex" in w and "only under launch-count caps" in w for w in warnings)
