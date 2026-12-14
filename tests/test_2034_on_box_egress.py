"""Card #2034: on_box_only follows where the arm sends the prompt.

Each test below does not pass on a8688f6 (the release before #2034), where
subscription, metered and mistral fall through to local and no backend
declares egress.
"""

import pytest
from swarph_cli.bench.backends import (
    MeteredGeminiBackend,
    MeteredMistralBackend,
    RuleBackend,
    SignalBackend,
    SubscriptionBackend,
    TypedHttpBackend,
)
from swarph_cli.bench.runner import ModelSpec, _arm_egress, parse_models, preflight

PACK = {"egress": "on_box_only"}


def _refused(spec, backend):
    runnable, warnings = preflight([spec], {spec.backend: backend}, pack=PACK)
    return runnable, warnings


@pytest.fixture(autouse=True)
def _native_cli_resolution(monkeypatch):
    # #2047: preflight's Windows shim check reads shutil.which; on a box with the npm
    # codex/claude shim on PATH it would warn about the shim instead of egress.
    from swarph_cli.bench import runner as _runner
    monkeypatch.setattr(_runner.shutil, "which", lambda name: f"/usr/bin/{name}")


def test_subscription_is_external():
    spec = parse_models("claude-opus-5-5:subscription")[0]
    backend = SubscriptionBackend(call_fn=lambda *_a: "ok")
    assert backend.egress == "external"
    assert _arm_egress(spec, backend) == "external"
    runnable, warnings = _refused(spec, backend)
    assert runnable == []
    assert any("on_box_only" in w and "claude-opus-5-5" in w for w in warnings)


def test_codex_is_external():
    spec = parse_models("gpt-5:codex")[0]
    backend = SubscriptionBackend(call_fn=lambda *_a: "ok")
    assert backend.egress == "external"
    assert _arm_egress(spec, backend) == "external"
    runnable, warnings = _refused(spec, backend)
    assert runnable == []
    assert any("on_box_only" in w and "gpt-5" in w for w in warnings)


def test_metered_gemini_is_external():
    spec = parse_models("gemini-2.5-pro:metered")[0]
    backend = MeteredGeminiBackend(api_key="k")
    assert backend.egress == "external"
    assert _arm_egress(spec, backend) == "external"
    runnable, warnings = _refused(spec, backend)
    assert runnable == []
    assert any("on_box_only" in w and "gemini-2.5-pro" in w for w in warnings)


def test_mistral_is_external():
    spec = parse_models("mistral-large:mistral")[0]
    backend = MeteredMistralBackend(api_key="k")
    assert backend.egress == "external"
    assert _arm_egress(spec, backend) == "external"
    runnable, warnings = _refused(spec, backend)
    assert runnable == []
    assert any("on_box_only" in w and "mistral-large" in w for w in warnings)


def test_rule_declares_local():
    spec = parse_models("rule:pkg:fn")[0]
    backend = RuleBackend()
    assert backend.egress == "local"
    assert _arm_egress(spec, backend) == "local"
    runnable, warnings = _refused(spec, backend)
    assert runnable == [spec]
    assert not any("on_box_only" in w for w in warnings)


def test_signal_declares_local():
    spec = parse_models("signal:pkg:fn")[0]
    backend = SignalBackend()
    assert backend.egress == "local"
    assert _arm_egress(spec, backend) == "local"
    runnable, warnings = _refused(spec, backend)
    assert runnable == [spec]
    assert not any("on_box_only" in w for w in warnings)


def test_unmarked_backend_defaults_to_external():
    class Fresh:
        def missing_creds(self):
            return []

    spec = ModelSpec(id="new", backend="fresh", label="new")
    backend = Fresh()
    assert _arm_egress(spec, backend) == "external"
    runnable, warnings = _refused(spec, backend)
    assert runnable == []
    assert any("on_box_only" in w and "--allow-egress new" in w for w in warnings)
    named, quiet = preflight(
        [spec], {"fresh": backend}, pack=PACK, allow_egress={"new"})
    assert named == [spec]
    assert not any("on_box_only" in w for w in quiet)


def test_on_box_only_refuses_each_external_arm_until_named():
    specs = parse_models(
        "claude-opus-5-5:subscription,gpt-5:codex,"
        "gemini-2.5-pro:metered,mistral-large:mistral")
    wired = SubscriptionBackend(call_fn=lambda *_a: "ok")
    backends = {
        "subscription": wired,
        "codex": wired,
        "metered": MeteredGeminiBackend(api_key="k"),
        "mistral": MeteredMistralBackend(api_key="k"),
    }
    runnable, warnings = preflight(specs, backends, pack=PACK)
    assert runnable == []
    assert len([w for w in warnings if "on_box_only" in w]) == 4
    one, quiet = preflight(
        specs, backends, pack=PACK, allow_egress={"gemini-2.5-pro"})
    assert [spec.id for spec in one] == ["gemini-2.5-pro"]
    assert len([w for w in quiet if "on_box_only" in w]) == 3


def test_unknown_egress_is_refused_on_box_only():
    class Inert:
        egress = "unknown"

        def missing_creds(self):
            return []

    spec = ModelSpec(id="odd", backend="odd", label="odd")
    backend = Inert()
    assert _arm_egress(spec, backend) == "external"
    runnable, warnings = preflight([spec], {"odd": backend}, pack=PACK)
    assert runnable == []
    assert any("on_box_only" in w and "odd" in w for w in warnings)

    for value in ("external", "Local", "", None, True):
        backend.egress = value
        assert _arm_egress(spec, backend) == "external"
        runnable, warnings = preflight([spec], {"odd": backend}, pack=PACK)
        assert runnable == []
        assert any("on_box_only" in w for w in warnings)

    bare = parse_models("typed-http:http://127.0.0.1:9")[0]
    assert _arm_egress(bare, TypedHttpBackend()) == "local"
    admitted, quiet = preflight(
        [bare], {"typed-http": TypedHttpBackend()}, pack=PACK)
    assert admitted == [bare]
    assert not any("on_box_only" in w for w in quiet)
