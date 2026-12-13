"""Card #2039 part 1: a claude :subscription arm is bounded by its launch count.

Before this change a hard limit skipped every claude arm, and an uncapped claude arm
retried a usage limit twice with 60 s and 300 s sleeps.
"""
import json
import subprocess

import pytest

from swarph_cli.bench.backends import SubscriptionBackend
from swarph_cli.bench.claude_cli import _managed_root as real_managed_root
from swarph_cli.bench.claude_cli import call as call_claude
from swarph_cli.bench.runner import ModelSpec, preflight, run_pack
from swarph_cli.commands.bench import _build_parser

_OK = [{"type": "system", "subtype": "init", "apiKeySource": "none"},
       {"type": "result", "result": "{\"answer\": \"YES\"}", "is_error": False,
        "usage": {"input_tokens": 10, "output_tokens": 1}}]
_LIMIT = [{"type": "system", "subtype": "init", "apiKeySource": "none"},
          {"type": "result", "result": "Claude usage limit reached", "is_error": True,
           "subtype": "success", "usage": {}}]


@pytest.fixture(autouse=True)
def _no_managed_settings(tmp_path, monkeypatch):
    # The real managed-settings directory differs per box; tests pin an empty one.
    import swarph_cli.bench.claude_cli as C
    monkeypatch.setattr(C, "_managed_root", lambda: tmp_path / "managed")


def _pack(n):
    return {"theme": "launches", "system": "Return YES", "tasks": [
        {"id": f"item-{i}", "type": "categorical", "expected": "YES", "prompt": f"q{i}"}
        for i in range(n)]}


_SUBSCRIBED = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
               "subscriptionType": "max", "email": "cell@example.invalid", "orgId": "org-fixture"}


def _status(payload):
    def status_runner(argv, **kwargs):
        assert argv == ["claude", "auth", "status", "--json"]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
    return status_runner


def _claude(launches, stream=_OK, status=_SUBSCRIBED):
    def runner(argv, **kwargs):
        launches.append(argv)
        out = "\n".join(json.dumps(e) for e in stream)
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    return SubscriptionBackend(call_fn=lambda mid, prompt, system: call_claude(
        mid, prompt, system, runner=runner, status_runner=_status(status)))


def _no_sleep(seconds):
    raise AssertionError(f"a subscription arm slept {seconds}s for a bench retry")


def test_a_capped_run_runs_the_claude_arm_until_its_launch_ceiling():
    launches = []
    result = run_pack([ModelSpec("claude-haiku-5-5", "subscription")], _pack(3),
                      {"subscription": _claude(launches)}, max_usd=1, max_claude_calls=2,
                      sleeper=_no_sleep)
    rows = result["detail"]["claude-haiku-5-5"]
    assert len(launches) == 2
    assert launches[0][:2] == ["claude", "-p"] and "--max-turns" in launches[0]
    assert [r["not_run"] for r in rows] == [None, None, "call_cap"]
    assert [r["distance"] for r in rows[:2]] == [0.0, 0.0]
    assert result["partial"] == "call_cap"
    assert "Claude: subscription, not metered" in result["admission"]["subscription_note"]


def test_preflight_keeps_a_claude_arm_under_a_hard_limit():
    specs = [ModelSpec("claude-haiku-5-5", "subscription")]
    runnable, warnings = preflight(specs, {"subscription": _claude([])}, pack=_pack(1), max_usd=1)
    assert runnable == specs
    assert warnings == []


def test_the_ledger_counts_claude_and_codex_launches_separately():
    claude, codex = [], []
    specs = [ModelSpec("claude-haiku-5-5", "subscription"), ModelSpec("claude-opus-5-5", "subscription"),
             ModelSpec("codex-model", "codex")]
    backends = {"subscription": _claude(claude),
                "codex": SubscriptionBackend(call_fn=lambda *a: codex.append(a) or "YES")}
    result = run_pack(specs, _pack(2), backends, max_calls=10, sleeper=_no_sleep)
    admission = result["admission"]
    assert len(claude) == 4 and len(codex) == 2
    assert admission["subscription_attempts_by_cli"] == {"claude": 4, "codex": 2}
    assert admission["subscription_attempts"] == 6
    assert [e["kind"] for e in admission["ledger"]] == ["subscription"] * 6
    assert admission["accounted_usd"] == 0.0


def test_an_uncapped_claude_arm_launches_once_per_task_and_never_retries():
    launches = []
    result = run_pack([ModelSpec("claude-haiku-5-5", "subscription")], _pack(3),
                      {"subscription": _claude(launches, _LIMIT)}, sleeper=_no_sleep)
    assert len(launches) == 1
    assert [r["not_run"] for r in result["detail"]["claude-haiku-5-5"]] == ["rate_limit"] * 3
    assert result["admission"]["subscription_attempts_by_cli"] == {"codex": 0, "claude": 1}


def test_the_claude_ceiling_applies_without_hard_limits():
    launches = []
    result = run_pack([ModelSpec("claude-haiku-5-5", "subscription")], _pack(3),
                      {"subscription": _claude(launches)}, max_claude_calls=1, sleeper=_no_sleep)
    assert len(launches) == 1
    assert result["detail"]["claude-haiku-5-5"][-1]["not_run"] == "call_cap"


@pytest.mark.parametrize("bad", [0, None, 1.5])
def test_the_claude_ceiling_must_be_a_positive_integer(bad):
    with pytest.raises(ValueError, match="max_claude_calls|Claude call ceiling"):
        run_pack([], _pack(1), {}, max_claude_calls=bad)


def test_bench_run_takes_max_claude_calls():
    parser = _build_parser()
    assert parser.parse_args(["run", "--models", "m:subscription", "--pack", "p"]).max_claude_calls == 56
    args = parser.parse_args(["run", "--models", "m:subscription", "--pack", "p", "--max-claude-calls", "3"])
    assert args.max_claude_calls == 3 and args.max_codex_calls == 56


_METERED_INIT_ONLY = [{"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"}]


def test_a_metered_source_without_a_result_is_billing_not_no_result():
    from swarph_cli.bench.claude_cli import parse_stream
    lines = [json.dumps(e) for e in _METERED_INIT_ONLY]
    assert parse_stream(lines).error == "billing:ANTHROPIC_API_KEY"
    assert parse_stream([json.dumps({"type": "system", "subtype": "init", "apiKeySource": "none"})]).error == "no_result"
    assert parse_stream([]).error == "no_result"


def test_a_metered_init_without_a_result_stops_every_arm_after_one_launch():
    # validate #9139: at fa79951 this made 5 launches (call_cap), aborted=False.
    launches = []
    specs = [ModelSpec("claude-haiku-5-5", "subscription"), ModelSpec("claude-opus-5-5", "subscription")]
    result = run_pack(specs, _pack(3), {"subscription": _claude(launches, _METERED_INIT_ONLY)},
                      max_usd=0, max_tokens=1, max_calls=5, sleeper=_no_sleep)
    assert len(launches) == 1
    assert result["aborted"] is True
    assert result["detail"]["claude-haiku-5-5"][0]["error"] == "billing:ANTHROPIC_API_KEY"
    rest = result["detail"]["claude-haiku-5-5"][1:] + result["detail"]["claude-opus-5-5"]
    assert [r["not_run"] for r in rest] == ["aborted"] * 5


@pytest.mark.parametrize("status, label", [
    ({**_SUBSCRIBED, "authMethod": "api_key", "subscriptionType": None}, "api_key/firstParty"),
    ({**_SUBSCRIBED, "authMethod": "oauth_token", "subscriptionType": None}, "oauth_token/firstParty"),
    ({**_SUBSCRIBED, "authMethod": "third_party", "apiProvider": "bedrock", "subscriptionType": None},
     "third_party/bedrock"),
    ({**_SUBSCRIBED, "loggedIn": False}, "claude.ai/firstParty"),
    ({**_SUBSCRIBED, "subscriptionType": None}, "claude.ai/firstParty"),
    ({**_SUBSCRIBED, "authMethod": "cell@example.invalid"}, "unknown"),
    ([], "unknown"),
])
def test_a_route_other_than_a_claude_ai_subscription_is_refused_before_launch(status, label):
    launches = []
    result = call_claude("claude-haiku-5-5", "q", "s", runner=lambda *a, **k: launches.append(a),
                         status_runner=_status(status))
    assert launches == []
    assert result.error == f"billing:{label}"
    assert "example.invalid" not in result.error and "org-fixture" not in result.error


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["claude"], 30), FileNotFoundError("claude"),
                                     "not json"])
def test_an_unreadable_status_is_refused_before_launch(failure):
    def status_runner(argv, **kwargs):
        if isinstance(failure, str):
            return subprocess.CompletedProcess(argv, 0, stdout=failure, stderr="")
        raise failure

    launches = []
    result = call_claude("claude-haiku-5-5", "q", "s", runner=lambda *a, **k: launches.append(a),
                         status_runner=status_runner)
    assert launches == [] and result.error == "billing:unknown"


def test_a_refused_route_makes_no_model_launch_and_stops_every_arm():
    launches = []
    specs = [ModelSpec("claude-haiku-5-5", "subscription"), ModelSpec("claude-opus-5-5", "subscription")]
    api_key = {**_SUBSCRIBED, "authMethod": "api_key", "subscriptionType": None}
    result = run_pack(specs, _pack(3), {"subscription": _claude(launches, status=api_key)},
                      max_usd=0, max_calls=5, sleeper=_no_sleep)
    assert launches == []
    assert result["aborted"] is True
    assert result["detail"]["claude-haiku-5-5"][0]["error"] == "billing:api_key/firstParty"


def test_the_child_env_drops_routing_names_the_status_check_cannot_see(monkeypatch):
    for name in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_GATEWAY", "CLAUDE_CODE_USE_BEDROCK", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "1")
    seen = []

    def status_runner(argv, **kwargs):
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(_SUBSCRIBED), stderr="")

    def runner(argv, **kwargs):
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, stdout="\n".join(json.dumps(e) for e in _OK), stderr="")

    assert call_claude("claude-haiku-5-5", "q", "s", runner=runner, status_runner=status_runner).error is None
    assert len(seen) == 2
    for env in seen:
        assert not [k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))]


@pytest.mark.parametrize("plan", ["pro", "team", "enterprise", True, "", [], {}, ["max"]])
def test_a_plan_not_yet_observed_on_a_subscription_launch_is_refused(plan):
    launches = []
    result = call_claude("claude-haiku-5-5", "q", "s", runner=lambda *a, **k: launches.append(a),
                         status_runner=_status({**_SUBSCRIBED, "subscriptionType": plan}))
    assert launches == [] and result.error == "billing:claude.ai/firstParty"


def test_a_failed_status_process_is_refused_even_with_subscription_json():
    def status_runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(_SUBSCRIBED), stderr="")

    launches = []
    result = call_claude("claude-haiku-5-5", "q", "s", runner=lambda *a, **k: launches.append(a),
                         status_runner=status_runner)
    assert launches == [] and result.error == "billing:unknown"


def _managed(tmp_path, name, payload):
    path = tmp_path / "managed" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))


@pytest.mark.parametrize("name, payload", [
    ("managed-settings.json", {"channelsEnabled": True, "env": {"CLAUDE_CODE_USE_GATEWAY": "1"}}),
    ("managed-settings.json", {"apiKeyHelper": "/usr/local/bin/key"}),
    ("managed-settings.d/10-gateway.json", {"env": {"ANTHROPIC_BASE_URL": "https://gateway.invalid"}}),
    ("managed-settings.json", "not json"),
    ("managed-settings.json", ["channelsEnabled"]),
    ("managed-settings.d", "a file where the drop-in directory should be"),
    ("managed-settings.json/x", {"channelsEnabled": True}),
])
def test_managed_settings_beyond_the_known_safe_keys_refuse_before_any_probe(tmp_path, name, payload):
    _managed(tmp_path, name, payload)
    probes, launches = [], []
    result = call_claude("claude-haiku-5-5", "q", "s", runner=lambda *a, **k: launches.append(a),
                         status_runner=lambda *a, **k: probes.append(a))
    assert probes == [] and launches == []
    assert result.error == "billing:managed_settings"


def test_managed_settings_with_only_channel_keys_still_launch(tmp_path):
    _managed(tmp_path, "managed-settings.json", {"channelsEnabled": True, "allowedChannelPlugins": ["x"]})
    launches = []
    run_pack([ModelSpec("claude-haiku-5-5", "subscription")], _pack(1),
             {"subscription": _claude(launches)}, max_usd=1, sleeper=_no_sleep)
    assert len(launches) == 1


@pytest.mark.parametrize("platform, wsl, root", [
    ("plan9", False, None), ("linux", True, None), ("linux", False, "/etc/claude-code")])
def test_wsl_and_unknown_platforms_have_no_verified_root(monkeypatch, platform, wsl, root):
    import swarph_cli.bench.claude_cli as C
    monkeypatch.setattr(C.sys, "platform", platform)
    monkeypatch.setattr(C, "_is_wsl", lambda: wsl)
    got = real_managed_root()
    assert (str(got) if got else None) == root
    assert C.managed_settings_refusal(None) == "managed_settings_unverified_platform"


def test_wsl_is_detected_from_the_distro_variable(monkeypatch):
    import swarph_cli.bench.claude_cli as C
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    assert C._is_wsl() is True
