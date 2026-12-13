"""Stub transport coverage for the bench hard-limit contract."""
import json
import subprocess

import pytest

from swarph_cli.bench.backends import HttpBackend, SubscriptionBackend
from swarph_cli.bench.codex_cli import call as call_codex
from swarph_cli.bench.providers import load_registry, provider_arm
from swarph_cli.bench.runner import ModelSpec, run_pack
from swarph_cli.commands.bench import run_bench


def _pack(*prompts):
    return {"theme": "admission", "system": "Return YES", "tasks": [
        {"id": f"item-{i}", "type": "categorical", "expected": "YES", "prompt": p}
        for i, p in enumerate(prompts)
    ]}


def _arm(replies, sent, **config):
    def send(_endpoint, _headers, body):
        sent.append(json.loads(body))
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return HttpBackend(
        name="flash", kind="semantic", base_url="https://api.deepseek.com",
        path="/chat/completions", model="deepseek-flash", max_output_tokens=600,
        transport=send, **config,
    )


def _run(arm, *prompts, **caps):
    return run_pack(
        [ModelSpec("flash", "provider", arm=arm)], _pack(*prompts), {},
        sleeper=lambda _: None, **caps,
    )


def _yes(usage):
    return (200, "OK", json.dumps({
        "choices": [{"message": {"content": "YES"}}],
        "usage": usage,
    }).encode())


@pytest.mark.parametrize("limit", ["max_usd", "max_usd_per_arm"])
def test_success_does_not_buy_a_next_attempt_that_would_cross_cap(limit):
    sent = []
    reply = _yes({"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5})
    output = _run(_arm(iter([reply]), sent, thinking=True), "short", "x" * 900, **{limit: 0.001})
    assert [row["not_run"] for row in output["detail"]["flash"]] == [None, "spend_cap"]
    assert len(sent) == 1
    assert sent[0]["max_tokens"] == 600
    assert sent[0]["thinking"] == {"type": "enabled"}


@pytest.mark.parametrize("unknown", [
    TimeoutError("provider may still be billing"),
    (429, "Too Many Requests", b""),
    _yes(None),
    _yes({"prompt_tokens": True, "completion_tokens": 2, "total_tokens": 3}),
    _yes({"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 4}),
])
def test_no_refund_for_unknown_usage_or_rate_limited_retry(unknown):
    sent = []
    output = _run(_arm(iter([unknown]), sent), "short", "short again", max_usd=0.001)
    assert len(sent) == 1
    assert output["detail"]["flash"][-1]["not_run"] == "spend_cap"
    assert output["admission"]["attempts"] == 1
    assert 0.00072 <= output["admission"]["accounted_usd"] <= 0.001


def test_consistent_provider_usage_refunds_headroom_and_counts_reasoning_once():
    sent = []
    reply = _yes({
        "prompt_tokens": 30, "completion_tokens": 40, "total_tokens": 70,
        "completion_tokens_details": {"reasoning_tokens": 35},
    })
    output = _run(_arm(iter([reply, reply]), sent, thinking=True), "short", "short again",
                  max_usd=0.001)
    assert len(sent) == 2
    assert output["admission"]["accounted_usd"] == pytest.approx(0.000114)
    assert output["board"][0]["total_tokens"] == 140


def test_duplicate_usage_key_does_not_refund():
    sent = []
    raw = (b'{"choices":[{"message":{"content":"YES"}}],"usage":'
           b'{"prompt_tokens":4000,"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}')
    output = _run(_arm(iter([(200, "OK", raw)]), sent), "short", "short again", max_usd=0.001)
    assert len(sent) == 1
    assert not output["admission"]["ledger"][0]["usage_verified"]


@pytest.mark.parametrize("response", [
    {},
    {"choices": [{"message": {}}]},
    {"choices": [{"message": {"content": "YES"}}], "completion_tokens_details": None},
])
def test_malformed_success_does_not_refund(response):
    sent = []
    usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    if "completion_tokens_details" in response:
        usage["completion_tokens_details"] = response["completion_tokens_details"]
    reply = 200, "OK", json.dumps({
        "usage": usage, **{k: v for k, v in response.items() if k == "choices"}
    }).encode()
    output = _run(_arm(iter([reply]), sent), "short", "short again", max_usd=0.001)
    assert len(sent) == 1
    assert not output["admission"]["ledger"][0]["usage_verified"]


def test_retries_are_finite_even_when_all_fit():
    sent = []
    reply = (429, "Too Many Requests", b"")
    output = _run(_arm(iter([reply] * 3), sent), "short", "second", max_usd=1)
    assert len(sent) == output["admission"]["attempts"] == 3
    assert output["detail"]["flash"][-1]["not_run"] == "rate_limit"


def test_retry_consumes_the_global_attempt_budget():
    sent = []
    output = _run(_arm(iter([(429, "Too Many Requests", b"")]), sent), "short",
                  max_usd=1, max_calls=1)
    assert len(sent) == output["admission"]["attempts"] == 1
    assert output["detail"]["flash"][0]["not_run"] == "call_cap"


def test_overreported_usage_stops_other_dispatches():
    sent = []
    reply = _yes({"prompt_tokens": 3, "completion_tokens": 601, "total_tokens": 604})
    output = _run(_arm(iter([reply]), sent), "short", "next", max_usd=1)
    assert len(sent) == 1
    assert output["partial"] == "provider_bound_violation"
    assert output["aborted"]


def test_global_spend_reserve_shared_across_arms():
    sent = []
    arm = _arm(iter([TimeoutError()]), sent)
    output = run_pack(
        [ModelSpec("idem", "provider", label, arm=arm) for label in ("a", "b")],
        _pack("short"), {}, max_usd=0.001,
    )
    assert len(sent) == 1
    assert output["detail"]["b"][0]["not_run"] == "spend_cap"


def test_exclusive_ledger_does_not_reset_budget_on_resume(tmp_path):
    sent = []
    ledger = tmp_path / "bench.json"
    arm = _arm(iter([TimeoutError()]), sent)
    _run(arm, "short", max_usd=1, ledger_path=str(ledger))
    with pytest.raises(FileExistsError):
        _run(arm, "short", max_usd=1, ledger_path=str(ledger))
    assert len(sent) == 1
    assert json.loads(ledger.read_text())["admission"]["attempts"] == 1


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-0.001", "invalid"])
def test_bad_money_caps_refuse_at_cli(value):
    with pytest.raises(SystemExit) as exc:
        run_bench(["run", "--pack", "not-opened", "--models", "any", "--max-usd=" + value])
    assert exc.value.code == 2


def test_pro_and_flash_alias_reserve_at_peak_even_if_registry_price_is_zero(tmp_path):
    registry = tmp_path / "providers.toml"
    registry.write_text("""
[flash]
kind = "semantic"
base_url = "https://api.deepseek.com"
model = "deepseek-v4-flash"
max_output_tokens = 600
thinking = true
price = { in_per_mtok = 0, out_per_mtok = 0 }

[pro]
kind = "semantic"
base_url = "https://api.deepseek.com"
model = "deepseek-v4-pro"
max_output_tokens = 600
thinking = false
""")
    config = load_registry(registry)
    sent = []
    def transport(_, __, raw):
        sent.append(json.loads(raw))
        return _yes({"prompt_tokens": 30, "completion_tokens": 40, "total_tokens": 70})

    specs = []
    for name in ("flash", "pro"):
        arm = provider_arm(name, config[name], None)
        arm.transport = transport
        specs.append(ModelSpec(name, "provider", arm=arm))
    result = run_pack(specs, _pack("short"), {}, max_usd=1)
    assert [body["model"] for body in sent] == ["deepseek-v4-flash", "deepseek-v4-pro"]
    assert [body["thinking"]["type"] for body in sent] == ["enabled", "disabled"]
    assert [e["accounted_usd"] for e in result["admission"]["ledger"]] == pytest.approx([
        0.000057, 0.000198])


def test_codex_is_bounded_by_launches_and_timeout_not_the_metered_tokens(tmp_path):
    cfg = tmp_path / "codex"
    cfg.mkdir()
    (cfg / "auth.json").write_text('{"auth_mode":"chatgpt"}')
    launches = []

    def runner(argv, **kwargs):
        launches.append((argv, kwargs["timeout"]))
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    def stub_cli(mid, prompt, system):
        return call_codex(mid, prompt, system, runner=runner, env={"CODEX_HOME": str(cfg)})

    # A $ or token cap no longer admits codex (#2042). This is the launch-count path:
    # one real launch, the 300s timeout, then the call ceiling. auth_mode still runs inside call.
    codex = SubscriptionBackend(call_fn=stub_cli)
    result = run_pack(
        [ModelSpec("codex-model", "codex")],
        _pack("one", "two"), {"codex": codex}, max_codex_calls=1,
    )
    assert len(launches) == 1
    assert launches[0][0][:2] == ["codex", "exec"]
    assert launches[0][1] == 300
    assert result["detail"]["codex-model"][-1]["not_run"] == "call_cap"
    assert result["admission"]["accounted_metered_tokens"] == 0
    assert "subscription, not metered, no token ceiling" in result["admission"]["subscription_note"]


def test_hard_run_refuses_legacy_http_even_with_allow_unpriced(tmp_path, monkeypatch, capsys):
    registry = tmp_path / "providers.toml"
    registry.write_text("""
[proxy]
kind = "semantic"
base_url = "https://unverified.example"
price = { in_per_mtok = 1, out_per_mtok = 1 }
""")
    def unexpected_http(*args, **kwargs):
        pytest.fail("an unproven endpoint received an attempt")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", unexpected_http)
    rc = run_bench(["run", "--models", "provider:proxy", "--pack", "packs/arithmetic_demo.json",
                    "--max-usd-per-arm", "1", "--allow-unpriced", "proxy",
                    "--providers", str(registry)])
    assert rc == 1
    assert "no proven single-attempt cost bound" in capsys.readouterr().err
