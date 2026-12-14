"""Card #2039 part 1: a claude :subscription arm is bounded by its launch count.

Main skipped every claude arm under any hard limit, and an uncapped claude arm retried a
usage limit twice with 60 s and 300 s sleeps. Now a claude arm runs under launch-count caps
(--max-calls, --max-claude-calls) after a route check, one launch per task, and stays out of
any run with --max-usd, --max-usd-per-arm or --max-tokens (plan-review #9152's bar).
"""
import json
import subprocess

import pytest

import swarph_cli.bench.claude_cli as C
from swarph_cli.bench.backends import SubscriptionBackend


@pytest.fixture(autouse=True)
def _cli_resolution_ignores_the_host_path(monkeypatch):
    import swarph_cli.bench.runner as runner
    from swarph_cli.commands import bench as bench_cmd

    def which(name):
        if name in ("codex", "claude"):
            return rf"C:\fake\{name}.exe"
        return None

    monkeypatch.setattr(runner.shutil, "which", which)
    monkeypatch.setattr(bench_cmd.shutil, "which", which)
from swarph_cli.bench.claude_cli import _managed_root as real_managed_root
from swarph_cli.bench.runner import ModelSpec, preflight, run_pack
from swarph_cli.commands.bench import _build_parser

_OK = [{"type": "system", "subtype": "init", "apiKeySource": "none"},
       {"type": "result", "result": "{\"answer\": \"YES\"}", "is_error": False,
        "usage": {"input_tokens": 10, "output_tokens": 1}}]
_LIMIT = [{"type": "system", "subtype": "init", "apiKeySource": "none"},
          {"type": "result", "result": "Claude usage limit reached", "is_error": True,
           "subtype": "success", "usage": {}}]
_METERED_INIT_ONLY = [{"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"}]
_SUBSCRIBED = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
               "subscriptionType": "max", "email": "cell@example.invalid", "orgId": "org-fixture"}
_CLAUDE = [ModelSpec("claude-haiku-5-5", "subscription"), ModelSpec("claude-opus-5-5", "subscription")]


@pytest.fixture(autouse=True)
def _no_managed_settings(tmp_path, monkeypatch):
    # The real managed-settings directory differs per box; tests pin an empty one.
    monkeypatch.setattr(C, "_managed_root", lambda: tmp_path / "managed")


def _pack(n):
    return {"theme": "launches", "system": "Return YES", "tasks": [
        {"id": f"item-{i}", "type": "categorical", "expected": "YES", "prompt": f"q{i}"}
        for i in range(n)]}


def _claude(launches, stream=_OK, route=None, checks=None):
    def runner(argv, **kwargs):
        launches.append(argv)
        out = "\n".join(json.dumps(e) for e in stream)
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    def route_check():
        if checks is not None:
            checks.append(1)
        return route

    return SubscriptionBackend(call_fn=lambda mid, prompt, system: C.call(mid, prompt, system, runner=runner),
                               route_check=route_check)


def _no_sleep(seconds):
    raise AssertionError(f"a subscription arm slept {seconds}s for a bench retry")


# ── launch-count caps ──────────────────────────────────────────────────────

def test_a_launch_capped_run_runs_the_claude_arm_until_its_ceiling():
    launches = []
    result = run_pack([_CLAUDE[0]], _pack(3), {"subscription": _claude(launches)},
                      max_calls=10, max_claude_calls=2, sleeper=_no_sleep)
    rows = result["detail"]["claude-haiku-5-5"]
    assert len(launches) == 2
    assert launches[0][:2] == ["claude", "-p"] and "--max-turns" in launches[0]
    assert [r["not_run"] for r in rows] == [None, None, "call_cap"]
    assert [r["distance"] for r in rows[:2]] == [0.0, 0.0]
    assert "Claude: subscription, not metered" in result["admission"]["subscription_note"]


def test_preflight_keeps_a_claude_arm_under_a_launch_cap():
    runnable, warnings = preflight([_CLAUDE[0]], {"subscription": _claude([])}, pack=_pack(1), max_calls=5)
    assert runnable == [_CLAUDE[0]] and warnings == []


def test_the_ledger_counts_claude_and_codex_launches_separately():
    claude, codex = [], []
    specs = [*_CLAUDE, ModelSpec("codex-model", "codex")]
    backends = {"subscription": _claude(claude),
                "codex": SubscriptionBackend(call_fn=lambda *a: codex.append(a) or "YES")}
    admission = run_pack(specs, _pack(2), backends, max_calls=10, sleeper=_no_sleep)["admission"]
    assert len(claude) == 4 and len(codex) == 2
    assert admission["subscription_attempts_by_cli"] == {"claude": 4, "codex": 2}
    assert admission["subscription_attempts"] == 6
    assert [e["kind"] for e in admission["ledger"]] == ["subscription"] * 6
    assert admission["route_refusals"] == []


def test_an_uncapped_claude_arm_launches_once_per_task_and_never_retries():
    launches, checks = [], []
    result = run_pack([_CLAUDE[0]], _pack(3), {"subscription": _claude(launches, _LIMIT, checks=checks)},
                      sleeper=_no_sleep)
    assert len(launches) == 1 and checks == []  # no route check without a hard limit
    assert [r["not_run"] for r in result["detail"]["claude-haiku-5-5"]] == ["rate_limit"] * 3
    assert result["admission"]["subscription_attempts_by_cli"] == {"codex": 0, "claude": 1}


def test_the_default_claude_ceiling_is_56_and_needs_no_route_check():
    launches, checks = [], []
    result = run_pack([_CLAUDE[0]], _pack(57), {"subscription": _claude(launches, checks=checks)},
                      sleeper=_no_sleep)
    assert len(launches) == 56 and checks == []
    assert result["detail"]["claude-haiku-5-5"][-1]["not_run"] == "call_cap"


def test_an_explicit_claude_ceiling_alone_is_a_cap_and_runs_the_route_check():
    launches, checks = [], []
    result = run_pack([_CLAUDE[0]], _pack(3), {"subscription": _claude(launches, checks=checks)},
                      max_claude_calls=1, sleeper=_no_sleep)
    assert len(launches) == 1 and checks == [1]
    assert result["detail"]["claude-haiku-5-5"][-1]["not_run"] == "call_cap"


@pytest.mark.parametrize("caps", [{"max_claude_calls": 1}, {"max_calls": 1}, {"max_calls": 1, "max_claude_calls": 1}])
def test_a_refusal_under_either_call_cap_makes_no_launch_and_is_reported(caps):
    launches, checks = [], []
    result = run_pack([_CLAUDE[0]], _pack(2), {"subscription": _claude(launches, route="api_key/firstParty",
                                                                        checks=checks)},
                      sleeper=_no_sleep, **caps)
    assert launches == [] and checks == [1]
    assert result["admission"]["route_refusals"] == [{"arm": "claude-haiku-5-5", "refusal": "api_key/firstParty"}]
    assert [r["not_run"] for r in result["detail"]["claude-haiku-5-5"]] == ["route_refused"] * 2


def test_the_cli_flag_spellings_reach_the_route_check(monkeypatch, tmp_path):
    import swarph_cli.commands.bench as bench_cmd
    seen = {}
    monkeypatch.setattr(bench_cmd, "run_pack", lambda *a, **k: seen.update(k) or {"board": [], "detail": {}})
    monkeypatch.setattr(bench_cmd, "preflight", lambda specs, *a, **k: (specs, []))
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps({"theme": "t", "system": "s", "tasks": [
        {"id": "a", "type": "categorical", "expected": "YES", "prompt": "q"}]}))
    for argv, want in ((["--max-claude-calls", "2"], 2), ([], None)):
        bench_cmd._cmd_run(_build_parser().parse_args(
            ["run", "--models", "m:subscription", "--pack", str(pack), "--report", "json", *argv]))
        assert seen["max_claude_calls"] == want


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_the_claude_ceiling_must_be_a_positive_integer(bad):
    with pytest.raises(ValueError, match="max_claude_calls|Claude call ceiling"):
        run_pack([], _pack(1), {}, max_claude_calls=bad)


def test_bench_run_takes_max_claude_calls():
    parser = _build_parser()
    assert parser.parse_args(["run", "--models", "m:subscription", "--pack", "p"]).max_claude_calls is None
    args = parser.parse_args(["run", "--models", "m:subscription", "--pack", "p", "--max-claude-calls", "3"])
    assert args.max_claude_calls == 3 and args.max_codex_calls == 56


# ── spend and token caps keep claude out ───────────────────────────────────

_SPEND_CAPS = [{"max_usd": 0}, {"max_usd": 5}, {"max_usd_per_arm": 0}, {"max_tokens": 1},
               {"max_usd": 0, "max_calls": 5}, {"max_tokens": 1000, "max_calls": 5}]


@pytest.mark.parametrize("caps", _SPEND_CAPS)
def test_a_spend_or_token_cap_makes_no_claude_launch(caps):
    launches, checks = [], []
    result = run_pack(_CLAUDE, _pack(2), {"subscription": _claude(launches, checks=checks)},
                      sleeper=_no_sleep, **caps)
    assert launches == [] and checks == []
    assert all(r["not_run"] == "launch_cap_only" for rows in result["detail"].values() for r in rows)
    assert result["admission"]["subscription_attempts_by_cli"]["claude"] == 0


@pytest.mark.parametrize("caps", _SPEND_CAPS)
def test_preflight_skips_a_claude_arm_under_a_spend_or_token_cap(caps):
    runnable, warnings = preflight([_CLAUDE[0]], {"subscription": _claude([])}, pack=_pack(1), **caps)
    assert runnable == []
    assert "only under launch-count caps" in warnings[0]


def test_a_mixed_run_under_a_spend_cap_skips_claude_and_codex():
    # #2042: a codex arm is under the same spend rule as claude. A launch-count
    # run still counts the two CLIs apart (test_the_ledger_counts_claude_and_codex_launches_separately).
    claude, codex = [], []
    specs = [_CLAUDE[0], ModelSpec("codex-model", "codex")]
    backends = {"subscription": _claude(claude),
                "codex": SubscriptionBackend(call_fn=lambda *a: codex.append(a) or "YES")}
    result = run_pack(specs, _pack(2), backends, max_usd=1, max_calls=10, sleeper=_no_sleep)
    assert claude == [] and codex == []
    assert [r["not_run"] for r in result["detail"]["claude-haiku-5-5"]] == ["launch_cap_only"] * 2
    assert [r["not_run"] for r in result["detail"]["codex-model"]] == ["launch_cap_only"] * 2


# ── route check before a capped arm's first launch ─────────────────────────

def test_a_refused_route_makes_no_launch_and_is_reported_apart_from_launches():
    launches, checks = [], []
    result = run_pack(_CLAUDE, _pack(3), {"subscription": _claude(launches, route="api_key/firstParty",
                                                                    checks=checks)},
                      max_calls=5, sleeper=_no_sleep)
    assert launches == [] and len(checks) == 2  # one check per arm, before its first launch
    assert all(r["not_run"] == "route_refused" for rows in result["detail"].values() for r in rows)
    admission = result["admission"]
    assert admission["route_refusals"] == [{"arm": "claude-haiku-5-5", "refusal": "api_key/firstParty"},
                                           {"arm": "claude-opus-5-5", "refusal": "api_key/firstParty"}]
    assert admission["subscription_attempts_by_cli"]["claude"] == 0 and admission["ledger"] == []


def test_a_capped_claude_arm_without_a_route_check_is_refused():
    launches = []
    backend = SubscriptionBackend(call_fn=lambda mid, p, s: launches.append(mid) or "YES")
    result = run_pack([_CLAUDE[0]], _pack(1), {"subscription": backend}, max_calls=5, sleeper=_no_sleep)
    assert launches == []
    assert result["admission"]["route_refusals"][0]["refusal"] == "unverified_route"


def test_a_route_check_that_raises_is_a_refusal():
    def boom():
        raise RuntimeError("probe failed")
    launches = []
    backend = SubscriptionBackend(call_fn=lambda mid, p, s: launches.append(mid) or "YES", route_check=boom)
    result = run_pack([_CLAUDE[0]], _pack(1), {"subscription": backend}, max_calls=5, sleeper=_no_sleep)
    assert launches == [] and result["admission"]["route_refusals"][0]["refusal"] == "unknown"


def test_a_metered_init_without_a_result_stops_every_arm_after_one_launch():
    # validate #9139: at fa79951 this made 5 launches (call_cap), aborted=False.
    launches = []
    result = run_pack(_CLAUDE, _pack(3), {"subscription": _claude(launches, _METERED_INIT_ONLY)},
                      max_calls=5, sleeper=_no_sleep)
    assert len(launches) == 1 and result["aborted"] is True
    assert result["detail"]["claude-haiku-5-5"][0]["error"] == "billing:ANTHROPIC_API_KEY"
    rest = result["detail"]["claude-haiku-5-5"][1:] + result["detail"]["claude-opus-5-5"]
    assert [r["not_run"] for r in rest] == ["aborted"] * 5


def test_a_metered_source_without_a_result_is_billing_not_no_result():
    lines = [json.dumps(e) for e in _METERED_INIT_ONLY]
    assert C.parse_stream(lines).error == "billing:ANTHROPIC_API_KEY"
    assert C.parse_stream([json.dumps({"type": "system", "subtype": "init", "apiKeySource": "none"})]).error == "no_result"
    assert C.parse_stream([]).error == "no_result"


# ── route_refusal itself ───────────────────────────────────────────────────

def _status(payload, rc=0):
    def status_runner(argv, **kwargs):
        assert argv == ["claude", "auth", "status", "--json"]
        assert not [k for k in kwargs["env"] if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))]
        return subprocess.CompletedProcess(argv, rc, stdout=json.dumps(payload), stderr="")
    return status_runner


def test_a_claude_ai_max_login_with_no_managed_settings_passes(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.invalid")  # dropped before the probe
    assert C.route_refusal(status_runner=_status(_SUBSCRIBED)) is None


@pytest.mark.parametrize("status, label", [
    ({**_SUBSCRIBED, "authMethod": "api_key", "subscriptionType": None}, "api_key/firstParty"),
    ({**_SUBSCRIBED, "authMethod": "oauth_token", "subscriptionType": None}, "oauth_token/firstParty"),
    ({**_SUBSCRIBED, "authMethod": "third_party", "apiProvider": "bedrock", "subscriptionType": None},
     "third_party/bedrock"),
    ({**_SUBSCRIBED, "loggedIn": False}, "claude.ai/firstParty"),
    *[({**_SUBSCRIBED, "subscriptionType": plan}, "claude.ai/firstParty")
      for plan in ("pro", "team", "", True, None, [], {}, ["max"])],
    ({**_SUBSCRIBED, "authMethod": "cell@example.invalid"}, "unknown"),
    ([], "unknown"),
])
def test_a_route_other_than_a_claude_ai_max_login_is_refused(status, label):
    got = C.route_refusal(status_runner=_status(status))
    assert got == label
    assert "example.invalid" not in got and "org-fixture" not in got


def test_a_failed_status_process_is_refused_even_with_subscription_json():
    assert C.route_refusal(status_runner=_status(_SUBSCRIBED, rc=1)) == "unknown"


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["claude"], 30), FileNotFoundError("claude")])
def test_an_unreadable_status_is_refused(failure):
    def status_runner(argv, **kwargs):
        raise failure
    assert C.route_refusal(status_runner=status_runner) == "unknown"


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
def test_managed_settings_beyond_the_channel_keys_refuse_before_the_probe(tmp_path, name, payload):
    _managed(tmp_path, name, payload)
    probes = []
    assert C.route_refusal(status_runner=lambda *a, **k: probes.append(a)) == "managed_settings"
    assert probes == []


def test_managed_settings_with_only_channel_keys_pass(tmp_path):
    _managed(tmp_path, "managed-settings.json", {"channelsEnabled": True, "allowedChannelPlugins": ["x"]})
    assert C.route_refusal(status_runner=_status(_SUBSCRIBED)) is None


@pytest.mark.parametrize("platform, wsl, root", [
    ("plan9", False, None), ("linux", True, None), ("linux", False, "/etc/claude-code"),
    ("win32", False, r"C:\Program Files\ClaudeCode")])
def test_wsl_and_unknown_platforms_have_no_verified_root(monkeypatch, platform, wsl, root):
    monkeypatch.setattr(C.sys, "platform", platform)
    monkeypatch.setattr(C, "_is_wsl", lambda: wsl)
    got = real_managed_root()
    got_s = str(got).replace("\\", "/") if got else None
    root_s = root.replace("\\", "/") if isinstance(root, str) else root
    assert got_s == root_s
    assert C.managed_settings_refusal(None) == "managed_settings_unverified_platform"


def test_wsl_detection_fails_closed(monkeypatch):
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    assert C._is_wsl() is True
    monkeypatch.delenv("WSL_DISTRO_NAME")
    monkeypatch.setattr(C.Path, "read_text", lambda *a, **k: (_ for _ in ()).throw(PermissionError()))
    assert C._is_wsl() is True  # unreadable /proc/version is not proof of native Linux


def test_call_itself_runs_no_route_probe():
    # dreaming (#1570) and uncapped runs keep main's behaviour: call() launches, then judges.
    launches = []

    def runner(argv, **kwargs):
        launches.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="\n".join(json.dumps(e) for e in _OK), stderr="")

    assert C.call("claude-haiku-5-5", "q", "s", runner=runner).error is None
    assert [a[:2] for a in launches] == [["claude", "-p"]]


def test_the_cli_wires_the_route_check_into_the_claude_lane(monkeypatch):
    import swarph_cli.commands.bench as bench_cmd
    monkeypatch.setattr(bench_cmd.shutil, "which", lambda name: f"/fake/{name}")
    backend = bench_cmd._default_backends()["subscription"]
    assert backend.route_check is C.route_refusal
    assert bench_cmd._default_backends()["codex"].route_check is None
