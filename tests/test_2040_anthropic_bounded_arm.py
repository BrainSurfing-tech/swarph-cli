"""Card #2040: the bounded Anthropic Messages bench arm.

Transport doubles only. No test here reaches Anthropic, LiteLLM or any other
host: the autouse guard makes every real socket connect raise, and
``test_socket_guard_is_live`` shows the guard fires on the real urllib path.
The price comes from the real ``swarph_shared.llm_cost.fetch_price_base``
reading a fresh fixture cache, so no price fetch is attempted either.
"""
import json
import socket
from decimal import Decimal

import pytest

from swarph_cli.bench import backends as bk
from swarph_cli.bench.backends import ANTHROPIC_PRICE_SOURCE, HttpBackend
from swarph_cli.bench.providers import RegistryError, load_registry, provider_arm
from swarph_cli.bench.runner import ModelSpec, preflight, run_pack
from swarph_cli.commands.bench import run_bench

KEY_ENV = "ANTHROPIC_API_KEY"
DUMMY_KEY = "dummy-2040-key-not-real"
SECOND_DUMMY = "second-dummy-2040"
CANARY = "BODY-CANARY-2040"
SYSTEM = "Return YES"
OPUS = "claude-opus-5-5"
# LiteLLM's unit: USD per token. $4 / $20 per 1M.
PRICE_BASE = {
    OPUS: {
        "litellm_provider": "anthropic",
        "input_cost_per_token": 4e-06,
        "output_cost_per_token": 2e-05,
        "cache_read_input_token_cost": 4e-07,
        "cache_creation_input_token_cost": 5e-06,
        "cache_creation_input_token_cost_above_1hr": 8e-06,
    },
    "claude-listed-without-price": {"litellm_provider": "anthropic", "mode": "chat"},
}
REGISTRY = """
[opus]
kind = "semantic"
base_url = "https://api.anthropic.com"
path = "/v1/messages"
model = "%s"
max_output_tokens = 600
thinking = true
auth = { env = "ANTHROPIC_API_KEY", header = "x-api-key" }
"""


@pytest.fixture(autouse=True)
def no_network(monkeypatch, tmp_path):
    """Every real connect raises; the price base is a fresh local fixture."""
    hits = []

    def refuse(*args, **kwargs):
        hits.append(args)
        raise RuntimeError("real socket refused by the #2040 test guard")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    from swarph_shared import llm_cost
    cache = tmp_path / "llm_price_base.json"
    cache.write_text(json.dumps(PRICE_BASE))
    monkeypatch.setattr(llm_cost, "CACHE_PATH", cache)
    monkeypatch.setenv(KEY_ENV, DUMMY_KEY)
    return hits


def _pack(*prompts):
    return {"theme": "anthropic", "system": SYSTEM, "tasks": [
        {"id": f"item-{i}", "type": "categorical", "expected": "YES", "prompt": p}
        for i, p in enumerate(prompts)
    ]}


class Double:
    """POST /v1/messages double. Records what the arm put on the wire."""

    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def __call__(self, endpoint, headers, raw):
        self.calls.append({"endpoint": endpoint, "headers": dict(headers), "raw": raw,
                           "body": json.loads(raw)})
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


_NO_GEO = object()


def _ok(usage, text="YES", geo="global"):
    """A 200 reply. usage.inference_geo is "global" unless ``geo`` says otherwise."""
    usage = dict(usage)
    if geo is not _NO_GEO:
        usage.setdefault("inference_geo", geo)
    return 200, "OK", json.dumps({
        "type": "message", "role": "assistant", "model": OPUS,
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
        "stop_reason": "end_turn", "usage": usage,
    }).encode()


def _arm(double, model=OPUS, **config):
    config.setdefault("thinking", True)
    return HttpBackend(
        name="opus", kind="semantic", base_url="https://api.anthropic.com",
        path="/v1/messages", model=model, max_output_tokens=600,
        auth={"env": KEY_ENV, "header": "x-api-key"}, transport=double, **config)


def _run(arm, *prompts, **caps):
    return run_pack([ModelSpec("opus", "provider", arm=arm)], _pack(*prompts), {},
                    sleeper=lambda _: None, **caps)


def _bound(prompt, system=SYSTEM):
    return 1024 + len(system.encode()) + len(prompt.encode())


def _usd(tokens_in, generated):
    return (tokens_in * 4 + generated * 20) / 1_000_000


# --- admission and the reservation -------------------------------------------------

def test_priced_arm_is_admitted_under_max_usd():
    spec = ModelSpec("opus", "provider", arm=_arm(Double()))
    runnable, warnings = preflight([spec], {}, max_usd=1)
    assert runnable == [spec]
    assert warnings == []


def test_price_is_the_llm_cost_row_converted_to_per_million():
    arm = _arm(Double())
    assert arm.anthropic_prices(OPUS) == (Decimal("4"), Decimal("20"))
    attempt = arm.bounded_attempt("opus", "short", SYSTEM)
    assert attempt.prices == (Decimal("4"), Decimal("20"))
    assert attempt.source == ANTHROPIC_PRICE_SOURCE


def test_price_is_pinned_once_per_model(monkeypatch):
    from swarph_shared import llm_cost
    reads = []
    real = llm_cost.fetch_price_base

    def counted(**kwargs):
        reads.append(1)
        return real(**kwargs)

    monkeypatch.setattr(llm_cost, "fetch_price_base", counted)
    double = Double(*[_ok({"input_tokens": 9, "output_tokens": 3})] * 3)
    _run(_arm(double), "a", "b", "c", max_usd=1)
    assert len(double.calls) == 3
    assert len(reads) == 1


def test_reserves_input_bound_plus_max_tokens_at_the_pinned_price():
    double = Double(TimeoutError("provider may still be billing"))
    output = _run(_arm(double), "short", max_usd=1)
    entry = output["admission"]["ledger"][0]
    assert entry["reserved_tokens"] == _bound("short") + 600
    assert entry["reserved_usd"] == pytest.approx(_usd(_bound("short"), 600))
    # Unknown usage: the whole reservation stays charged.
    assert entry["accounted_usd"] == entry["reserved_usd"]
    assert not entry["usage_verified"]
    assert output["detail"]["opus"][0]["error"]


def test_reservation_refuses_an_attempt_the_cap_cannot_cover():
    double = Double()
    cap = _usd(_bound("short"), 600) * 0.99
    output = _run(_arm(double), "short", max_usd=cap)
    assert double.calls == []
    assert output["detail"]["opus"][0]["not_run"] == "spend_cap"


def test_verified_usage_reconciles_to_the_measured_cost():
    double = Double(_ok({"input_tokens": 30, "output_tokens": 40}))
    output = _run(_arm(double), "short", max_usd=1)
    entry = output["admission"]["ledger"][0]
    assert entry["usage_verified"]
    assert entry["accounted_tokens"] == 70
    assert entry["accounted_usd"] == pytest.approx(_usd(30, 40))
    assert output["admission"]["accounted_usd"] == pytest.approx(_usd(30, 40))
    row = output["detail"]["opus"][0]
    assert (row["tokens_in"], row["tokens_out"], row["text"]) == (30, 40, "YES")
    assert output["board"][0]["price_source"] == ANTHROPIC_PRICE_SOURCE


# --- the wire: body and headers ----------------------------------------------------

def test_request_body_and_headers():
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}))
    _run(_arm(double), "short", max_usd=1)
    (call,) = double.calls
    assert call["endpoint"] == "https://api.anthropic.com/v1/messages"
    assert call["headers"]["x-api-key"] == DUMMY_KEY
    assert call["headers"]["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in call["headers"]
    body = call["body"]
    assert set(body) == {"model", "max_tokens", "inference_geo", "messages", "system",
                         "thinking"}
    assert body["inference_geo"] == "global"
    assert body["model"] == OPUS
    assert body["max_tokens"] == 600
    assert body["thinking"] == {"type": "adaptive"}
    assert body["system"] == SYSTEM
    assert body["messages"] == [{"role": "user", "content": "short"}]
    assert b"budget_tokens" not in call["raw"]
    assert b"cache_control" not in call["raw"]


def test_thinking_off_omits_the_field_and_keeps_max_tokens():
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}))
    _run(_arm(double, thinking=False), "short", max_usd=1)
    body = double.calls[0]["body"]
    assert "thinking" not in body
    assert body["max_tokens"] == 600


def test_key_is_read_from_the_env_name_at_dispatch(monkeypatch):
    monkeypatch.setenv(KEY_ENV, SECOND_DUMMY)
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}))
    _run(_arm(double), "short", max_usd=1)
    assert double.calls[0]["headers"]["x-api-key"] == SECOND_DUMMY


def test_missing_key_is_skipped_at_preflight(monkeypatch):
    monkeypatch.delenv(KEY_ENV)
    spec = ModelSpec("opus", "provider", arm=_arm(Double()))
    runnable, warnings = preflight([spec], {}, max_usd=1)
    assert runnable == []
    assert any(KEY_ENV in w for w in warnings)


# --- usage over the reservation ----------------------------------------------------

@pytest.mark.parametrize("usage", [
    {"input_tokens": 5000, "output_tokens": 3},   # input above the byte bound
    {"input_tokens": 9, "output_tokens": 601},    # output above max_tokens
])
def test_usage_over_the_reservation_aborts_the_run(usage):
    double = Double(_ok(usage))
    output = _run(_arm(double), "short", "next", max_usd=1)
    assert len(double.calls) == 1
    assert output["partial"] == "provider_bound_violation"
    assert output["aborted"]
    assert [r["not_run"] for r in output["detail"]["opus"]] == [
        "provider_bound_violation", "aborted"]


# --- cache -------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["cache_creation_input_tokens", "cache_read_input_tokens"])
@pytest.mark.parametrize("value", [1, 4096, "7", True, -1])
def test_cache_tokens_are_refused_and_stop_the_run(field, value):
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3, field: value}))
    output = _run(_arm(double), "short", "next", max_usd=1)
    assert len(double.calls) == 1
    rows = output["detail"]["opus"]
    assert rows[0]["error"].startswith("billing:cache_tokens")
    assert rows[0]["text"] == ""
    assert output["aborted"]
    entry = output["admission"]["ledger"][0]
    assert not entry["usage_verified"]
    assert entry["accounted_usd"] == entry["reserved_usd"]


@pytest.mark.parametrize("cache", [{}, {"cache_creation_input_tokens": 0,
                                        "cache_read_input_tokens": None}])
def test_absent_or_zero_cache_fields_count_as_zero(cache):
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3, **cache}))
    output = _run(_arm(double), "short", max_usd=1)
    assert output["admission"]["ledger"][0]["usage_verified"]
    assert output["detail"]["opus"][0]["error"] is None


# --- non-2xx -----------------------------------------------------------------------

STATUSES = [
    (400, "Bad Request"), (401, "Unauthorized"), (429, "Too Many Requests"),
    (500, "Internal Server Error"), (529, "Overloaded"),
]


@pytest.mark.parametrize("status,reason", STATUSES)
def test_non_2xx_is_status_and_reason_without_the_body(status, reason, capsys, caplog):
    body = json.dumps({"type": "error", "error": {"type": "x", "message": CANARY}}).encode()
    double = Double((status, reason, body))
    output = _run(_arm(double), "short", max_usd=1)
    row = output["detail"]["opus"][0]
    assert row["error"] == f"HTTP {status} {reason}"
    captured = capsys.readouterr()
    for text in (json.dumps(output), captured.out, captured.err, caplog.text):
        assert CANARY not in text
        assert DUMMY_KEY not in text


def test_a_key_echoed_in_the_reason_is_redacted():
    double = Double((401, f"bad key {DUMMY_KEY}", b""))
    output = _run(_arm(double), "short", max_usd=1)
    assert DUMMY_KEY not in json.dumps(output)
    assert output["detail"]["opus"][0]["error"] == f"HTTP 401 bad key <redacted:{KEY_ENV}>"


@pytest.mark.parametrize("status,reason", [(429, "Too Many Requests"), (529, "Overloaded")])
def test_rate_limit_and_overload_keep_the_whole_reservation(status, reason):
    double = Double((status, reason, b'{"type":"error"}'), (status, reason, b"{}"))
    output = _run(_arm(double), "short", "again", max_usd=1)
    assert len(double.calls) == 2
    reserved = _usd(_bound("short"), 600) + _usd(_bound("again"), 600)
    assert output["admission"]["accounted_usd"] == pytest.approx(reserved)
    for entry in output["admission"]["ledger"]:
        assert not entry["usage_verified"]
        assert entry["accounted_usd"] == entry["reserved_usd"]


# --- an unpriced model fails closed ------------------------------------------------

@pytest.mark.parametrize("model", ["claude-listed-without-price", "claude-not-in-the-base"])
@pytest.mark.parametrize("cap", [{"max_usd": 1}, {"max_usd_per_arm": 1}, {"max_tokens": 10**6},
                                 {"max_calls": 5}])
def test_unpriced_model_is_refused_under_a_cap(model, cap):
    double = Double()
    spec = ModelSpec("opus", "provider", arm=_arm(double, model=model))
    runnable, warnings = preflight([spec], {}, **cap)
    assert runnable == []
    assert any("no proven single-attempt cost bound" in w for w in warnings)
    output = run_pack([spec], _pack("short"), {}, **cap)
    assert double.calls == []
    assert output["detail"]["opus"][0]["not_run"] == "uncapped_backend"


def test_price_base_failure_is_unpriced(monkeypatch):
    from swarph_shared import llm_cost

    def no_base(**kwargs):
        raise llm_cost.PriceFetchError("no live fetch and no usable cache")

    monkeypatch.setattr(llm_cost, "fetch_price_base", no_base)
    spec = ModelSpec("opus", "provider", arm=_arm(Double()))
    runnable, _ = preflight([spec], {}, max_usd=1)
    assert runnable == []


@pytest.mark.parametrize("rate", [0.0, -4e-06, float("nan"), float("inf")])
def test_nonpositive_or_nonfinite_rate_is_unpriced(monkeypatch, rate):
    from swarph_shared import llm_cost
    row = llm_cost.PriceRow(input=rate, output=2e-05)
    monkeypatch.setattr(llm_cost, "fetch_price_base", lambda **kw: {OPUS: row})
    assert _arm(Double()).anthropic_prices(OPUS) is None


def test_partner_rows_are_not_first_party_prices(monkeypatch):
    from swarph_shared import llm_cost
    row = llm_cost.PriceRow(input=4e-06, output=2e-05)
    monkeypatch.setattr(llm_cost, "fetch_price_base",
                        lambda **kw: {f"vertex_ai/{OPUS}": row, f"bedrock/{OPUS}": row})
    assert _arm(Double()).anthropic_prices(OPUS) is None
    monkeypatch.setattr(llm_cost, "fetch_price_base", lambda **kw: {f"anthropic/{OPUS}": row})
    assert _arm(Double()).anthropic_prices(OPUS) == (Decimal("4"), Decimal("20"))


# --- the input bound ---------------------------------------------------------------

def test_input_bound_counts_utf8_bytes_of_system_and_prompt():
    prompt = "é" * 10 + "🙂"
    attempt = _arm(Double()).bounded_attempt("opus", prompt, SYSTEM)
    assert attempt.input_limit == 1024 + len(SYSTEM) + 20 + 4
    assert attempt.output_limit == 600


def test_prompt_over_the_input_ceiling_is_never_sent():
    huge = "x" * 100_000
    double = Double()
    output = _run(_arm(double), huge, max_usd=100)
    assert double.calls == []
    assert output["detail"]["opus"][0]["not_run"] == "uncapped_backend"
    result = _arm(double).generate("opus", huge, SYSTEM)
    assert double.calls == []
    assert "exceeds 100000" in result.error


# --- egress ------------------------------------------------------------------------

def test_on_box_only_refuses_without_allow_egress_and_admits_with_it():
    arm = _arm(Double())
    assert arm.egress == "external"
    spec = ModelSpec("opus", "provider", provider="opus", arm=arm)
    pack = {"egress": "on_box_only"}
    runnable, warnings = preflight([spec], {}, pack=pack, max_usd=1)
    assert runnable == []
    assert any("on_box_only" in w and "--allow-egress opus" in w for w in warnings)
    named, quiet = preflight([spec], {}, pack=pack, allow_egress={"opus"}, max_usd=1)
    assert named == [spec]
    assert quiet == []


def test_registry_entry_is_external_and_cannot_claim_local(tmp_path):
    reg = tmp_path / "p.toml"
    reg.write_text(REGISTRY % OPUS)
    entry = load_registry(reg)["opus"]
    assert entry["egress"] == "external"
    reg.write_text(REGISTRY % OPUS + 'egress = "local"\n')
    with pytest.raises(RegistryError):
        load_registry(reg)


def test_cli_on_box_only_pack_refuses_then_allows(tmp_path, monkeypatch, capsys):
    reg = tmp_path / "p.toml"
    reg.write_text(REGISTRY % OPUS)
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps({**_pack("short"), "egress": "on_box_only"}))
    sent = []
    _fake_opener(monkeypatch, sent, 200, "OK", _ok({"input_tokens": 9, "output_tokens": 3})[2])
    argv = ["run", "--models", "provider:opus", "--pack", str(pack), "--providers", str(reg),
            "--max-usd", "1", "--report", "json"]
    assert run_bench(argv) == 1
    assert "--allow-egress opus" in capsys.readouterr().err
    assert sent == []
    assert run_bench(argv + ["--allow-egress", "opus"]) == 0
    assert len(sent) == 1


# --- registry ----------------------------------------------------------------------

def test_documented_registry_entry_builds_the_anthropic_arm(tmp_path):
    # The worked example lives in docs/examples/bench_providers.toml, which
    # ships in a separate docs PR; this is the same entry inline.
    reg = tmp_path / "p.toml"
    reg.write_text(REGISTRY % OPUS + 'inference_geo = "global"\n')
    entry = load_registry(reg)["opus"]
    assert entry["base_url"] == "https://api.anthropic.com"
    assert entry["path"] == "/v1/messages"
    assert entry["auth"] == {"env": KEY_ENV, "header": "x-api-key"}
    assert entry["model"] == OPUS
    arm = provider_arm("opus", entry, None)
    assert arm.is_anthropic()
    assert arm.supports_bounded_attempt("opus")


def test_path_defaults_to_messages_for_the_anthropic_base(tmp_path):
    reg = tmp_path / "p.toml"
    reg.write_text((REGISTRY % OPUS).replace('path = "/v1/messages"\n', ""))
    assert load_registry(reg)["opus"]["path"] == "/v1/messages"


@pytest.mark.parametrize("auth", [
    'auth = { env = "ANTHROPIC_API_KEY", header = "Authorization", scheme = "Bearer" }',
    'auth = { env = "ANTHROPIC_API_KEY", header = "x-api-key", scheme = "Bearer" }',
    "",
])
def test_registry_refuses_any_other_key_placement(tmp_path, auth):
    reg = tmp_path / "p.toml"
    reg.write_text((REGISTRY % OPUS).replace(
        'auth = { env = "ANTHROPIC_API_KEY", header = "x-api-key" }', auth))
    with pytest.raises(RegistryError, match="x-api-key"):
        provider_arm("opus", load_registry(reg)["opus"], None)


def test_registry_refuses_an_anthropic_entry_without_a_model(tmp_path):
    reg = tmp_path / "p.toml"
    reg.write_text((REGISTRY % OPUS).replace(f'model = "{OPUS}"\n', ""))
    with pytest.raises(RegistryError, match="exact model"):
        provider_arm("opus", load_registry(reg)["opus"], None)


def test_help_lists_the_anthropic_provider(capsys):
    with pytest.raises(SystemExit):
        run_bench(["run", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "anthropic" in out
    assert "x-api-key" in out
    assert "https://api.anthropic.com" in out
    assert "always sends inference_geo=global" in out
    assert "never inherits the workspace default" in out
    assert "never retries on another geography" in out


# --- the real urllib path, with no socket ------------------------------------------

class _Resp:
    """A fake http.client response. ``raw`` may be an exception for read() to raise."""

    def __init__(self, status, reason, raw, close_error=None):
        self.status, self.reason, self._raw = status, reason, raw
        self.close_error = close_error
        self.reads = 0

    def read(self, *args):
        self.reads += 1
        if isinstance(self._raw, BaseException):
            raise self._raw
        return self._raw

    def close(self):
        if self.close_error is not None:
            raise self.close_error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _fake_opener(monkeypatch, sent, status, reason, raw):
    def open_(req, timeout=None):
        sent.append({"url": req.full_url, "headers": dict(req.header_items()),
                     "body": json.loads(req.data)})
        return _Resp(status, reason, raw)

    monkeypatch.setattr(bk._AUTH_HTTP_OPENER, "open", open_)


def test_cli_run_end_to_end_through_the_real_send_path(tmp_path, monkeypatch, capsys):
    reg = tmp_path / "p.toml"
    reg.write_text(REGISTRY % OPUS)
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps(_pack("short")))
    sent = []
    _fake_opener(monkeypatch, sent, 200, "OK", _ok({"input_tokens": 30, "output_tokens": 40})[2])
    rc = run_bench(["run", "--models", "provider:opus", "--pack", str(pack),
                    "--providers", str(reg), "--max-usd", "1", "--report", "json"])
    out = capsys.readouterr().out
    assert rc == 0
    (req,) = sent
    assert req["url"] == "https://api.anthropic.com/v1/messages"
    headers = {k.lower(): v for k, v in req["headers"].items()}
    assert headers["x-api-key"] == DUMMY_KEY
    assert headers["anthropic-version"] == "2023-06-01"
    assert req["body"]["max_tokens"] == 600
    assert req["body"]["thinking"] == {"type": "adaptive"}
    result = json.loads(out)
    assert result["admission"]["accounted_usd"] == pytest.approx(_usd(30, 40))
    assert DUMMY_KEY not in out


def test_socket_guard_is_live(no_network):
    """Positive control: with no double, the arm reaches urllib and the guard."""
    arm = _arm(None)
    result = arm.generate("opus", "short", SYSTEM)
    assert no_network, "the arm did not try to connect, so the guard proved nothing"
    assert "refused by the #2040 test guard" in result.error
    assert result.tokens_in == 0 and not result.usage_verified


@pytest.mark.parametrize("change", [
    lambda w: {**w, "max_tokens": 128000},
    lambda w: {**w, "thinking": {"type": "enabled", "budget_tokens": 1}},
    lambda w: {**w, "cache_control": {"type": "ephemeral"}},
    lambda w: {**w, "inference_geo": "us"},
    lambda w: {k: v for k, v in w.items() if k != "inference_geo"},
    lambda w: {k: v for k, v in w.items() if k != "max_tokens"},
])
def test_outbound_scrub_cannot_change_the_bounded_controls(monkeypatch, change):
    real = bk.encode_outbound_json

    def altered(body, **kwargs):
        return json.dumps(change(json.loads(real(body, **kwargs)))).encode()

    monkeypatch.setattr(bk, "encode_outbound_json", altered)
    double = Double()
    with pytest.raises(ValueError, match="scrub changed bounded generation controls"):
        _arm(double).bounded_attempt("opus", "short", SYSTEM)
    assert double.calls == []


# --- inference_geo: the arm pins global routing (plan-review #9143) ----------------

def test_body_always_pins_global_routing_even_when_the_registry_omits_it(tmp_path):
    reg = tmp_path / "p.toml"
    reg.write_text(REGISTRY % OPUS)
    entry = load_registry(reg)["opus"]
    assert "inference_geo" not in entry
    arm = provider_arm("opus", entry, None)
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    arm.transport = double
    _run(arm, "short", "again", max_usd=1)
    assert [c["body"]["inference_geo"] for c in double.calls] == ["global", "global"]
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}))
    _run(_arm(double, thinking=False), "short")  # uncapped path too
    assert double.calls[0]["body"]["inference_geo"] == "global"


def test_registry_accepts_explicit_global(tmp_path):
    reg = tmp_path / "p.toml"
    reg.write_text(REGISTRY % OPUS + 'inference_geo = "global"\n')
    arm = provider_arm("opus", load_registry(reg)["opus"], None)
    assert arm.supports_bounded_attempt("opus")


@pytest.mark.parametrize("value", ['"us"', '"US"', '"eu"', '""', "true", "1"])
def test_registry_refuses_any_routing_but_global(tmp_path, value):
    reg = tmp_path / "p.toml"
    reg.write_text(REGISTRY % OPUS + f"inference_geo = {value}\n")
    with pytest.raises(RegistryError, match="US-only routing is not supported"):
        load_registry(reg)


def test_registry_refuses_inference_geo_off_the_anthropic_entry(tmp_path):
    reg = tmp_path / "p.toml"
    reg.write_text("""
[flash]
kind = "semantic"
base_url = "https://api.deepseek.com"
model = "deepseek-flash"
inference_geo = "global"
""")
    with pytest.raises(RegistryError, match="only to Anthropic Messages"):
        load_registry(reg)


@pytest.mark.parametrize("geo", ["us", None, _NO_GEO, "", "GLOBAL", 1])
def test_routing_other_than_global_is_refused_and_stops_the_run(geo):
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}, geo=geo))
    output = _run(_arm(double), "short", "next", max_usd=1)
    assert len(double.calls) == 1
    rows = output["detail"]["opus"]
    assert rows[0]["error"].startswith("billing:inference_geo")
    assert rows[0]["text"] == ""
    assert [r["not_run"] for r in rows] == ["aborted", "aborted"]
    assert output["aborted"]
    entry = output["admission"]["ledger"][0]
    assert not entry["usage_verified"]
    assert entry["accounted_usd"] == entry["reserved_usd"]


def test_us_usage_at_a_base_priced_reservation_is_caught():
    """gpt-lc's counterexample: usage that exactly fills a base-price reservation.

    At base price it costs the reservation; billed at 1.1x for "us" routing it
    costs 10% more than was reserved. The cap must not record it as fitting.
    """
    bound = _bound("short")
    reserved = _usd(bound, 600)
    usage = {"input_tokens": bound, "output_tokens": 600}
    assert _usd(usage["input_tokens"], usage["output_tokens"]) == pytest.approx(reserved)
    assert 1.1 * reserved > reserved
    double = Double(_ok(usage, geo="us"))
    output = _run(_arm(double), "short", max_usd=reserved)
    entry = output["admission"]["ledger"][0]
    assert not entry["usage_verified"]
    assert entry["accounted_usd"] == pytest.approx(reserved)
    assert output["detail"]["opus"][0]["error"].startswith("billing:inference_geo")
    assert output["aborted"]
    # Control: the same usage on global routing is accepted at the base price.
    double = Double(_ok(usage, geo="global"))
    output = _run(_arm(double), "short", max_usd=reserved)
    assert output["admission"]["ledger"][0]["usage_verified"]
    assert not output["aborted"]


def test_http_400_is_reported_without_the_body_and_stops_the_arm():
    body = json.dumps({"type": "error", "error": {
        "type": "invalid_request_error",
        "message": f"inference_geo global is not allowed for this workspace {CANARY}"}}).encode()
    double = Double((400, "Bad Request", body))
    other = Double(_ok({"input_tokens": 9, "output_tokens": 3}))
    output = run_pack(
        [ModelSpec("opus", "provider", "opus", arm=_arm(double)),
         ModelSpec("opus", "provider", "other", arm=_arm(other))],
        _pack("first", "second"), {}, sleeper=lambda _: None, max_usd=1)
    assert len(double.calls) == 1, "task 2 was dispatched after a 400"
    rows = output["detail"]["opus"]
    assert rows[0]["error"] == "HTTP 400 Bad Request"
    assert rows[1]["not_run"] == "provider_refused"
    assert output["partial"] == "provider_refused"
    assert CANARY not in json.dumps(output)
    # Only this arm stops; the other arm still runs both tasks.
    assert len(other.calls) == 2
    assert [r["error"] for r in output["detail"]["other"]] == [None, None]


def test_http_400_stops_the_arm_without_a_cap_too():
    double = Double((400, "Bad Request", b"{}"))
    output = _run(_arm(double), "first", "second")
    assert len(double.calls) == 1
    assert output["detail"]["opus"][1]["not_run"] == "provider_refused"


@pytest.mark.parametrize("status,reason", [(401, "Unauthorized"), (429, "Too Many Requests"),
                                           (500, "Internal Server Error"), (529, "Overloaded")])
def test_other_non_2xx_fail_the_task_and_the_arm_goes_on(status, reason):
    double = Double((status, reason, b"{}"), _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", max_usd=1)
    assert len(double.calls) == 2
    assert [r["error"] for r in output["detail"]["opus"]] == [f"HTTP {status} {reason}", None]


# --- 2xx settlement order: routing and usage before content (plan-review #9175) ----

def _raw(payload):
    return 200, "OK", json.dumps(payload).encode()


MALFORMED_CONTENT = [
    "not-a-list",
    [{"type": "text", "text": 7}],
    ["not-a-block"],
    {"type": "text", "text": CANARY},
]


def _assert_one_dispatch_full_reserve_aborted(double, output, prefix):
    assert len(double.calls) == 1, "a second task was dispatched"
    rows = output["detail"]["opus"]
    assert rows[0]["error"].startswith(prefix), rows[0]["error"]
    assert [r["not_run"] for r in rows] == ["aborted", "aborted", "aborted"]
    assert output["aborted"] is True
    (entry,) = output["admission"]["ledger"]
    assert not entry["usage_verified"]
    assert entry["accounted_usd"] == entry["reserved_usd"] == pytest.approx(
        _usd(_bound("first"), 600))
    assert CANARY not in json.dumps(output)


@pytest.mark.parametrize("content", MALFORMED_CONTENT)
@pytest.mark.parametrize("geo", ["us", _NO_GEO])
def test_malformed_content_with_unpriced_or_missing_geo_is_a_billing_abort(content, geo):
    usage = {"input_tokens": 9, "output_tokens": 3}
    if geo is not _NO_GEO:
        usage["inference_geo"] = geo
    double = Double(_raw({"content": content, "usage": usage}),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", "third", max_usd=1)
    _assert_one_dispatch_full_reserve_aborted(double, output, "billing:inference_geo")


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2]", b"", b"null", b'"text"',
                                 b'{"usage": {"inference_geo": "global"}, "usage": {}}',
                                 b'{"usage": NaN}', b"\xff\xfe"])
def test_unreadable_2xx_body_is_a_billing_abort(raw):
    double = Double((200, "OK", raw), _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", "third", max_usd=1)
    _assert_one_dispatch_full_reserve_aborted(double, output, "billing:unreadable_response")


@pytest.mark.parametrize("usage", [None, [], "global", 7, [{"inference_geo": "global"}]])
def test_usage_that_is_not_an_object_is_a_billing_abort(usage):
    double = Double(_raw({"content": [{"type": "text", "text": "YES"}], "usage": usage}),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", "third", max_usd=1)
    _assert_one_dispatch_full_reserve_aborted(double, output, "billing:inference_geo")


@pytest.mark.parametrize("tokens", [
    {"output_tokens": 3},
    {"input_tokens": "9", "output_tokens": 3},
    {"input_tokens": True, "output_tokens": 3},
    {"input_tokens": 0, "output_tokens": 3},
    {"input_tokens": 9, "output_tokens": -1},
    {"input_tokens": 9, "output_tokens": 0},   # text with zero output tokens
])
def test_unreadable_usage_after_global_is_a_billing_abort(tokens):
    double = Double(_ok(tokens), _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", "third", max_usd=1)
    _assert_one_dispatch_full_reserve_aborted(double, output, "billing:unreadable_usage")


def test_handler_exception_before_verification_is_a_billing_abort(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError(f"unexpected handler failure {CANARY}")

    monkeypatch.setattr(bk, "_anthropic_result", boom)
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", "third", max_usd=1)
    _assert_one_dispatch_full_reserve_aborted(double, output, "billing:unreadable_response")


@pytest.mark.parametrize("content", MALFORMED_CONTENT)
def test_control_malformed_content_with_verified_global_is_a_task_error(content):
    """gpt-lc's control: routing and usage are proven, so the attempt is
    priced at its measured usage, the task fails, and the run goes on."""
    double = Double(_raw({"content": content, "usage": {
                        "input_tokens": 9, "output_tokens": 3, "inference_geo": "global"}}),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", max_usd=1)
    assert len(double.calls) == 2
    assert not output["aborted"]
    rows = output["detail"]["opus"]
    assert rows[0]["error"] == "semantic response content is malformed"
    assert rows[1]["error"] is None
    first = output["admission"]["ledger"][0]
    assert first["usage_verified"]
    assert first["accounted_usd"] == pytest.approx(_usd(9, 3))
    assert CANARY not in json.dumps(output)


def test_geo_is_checked_before_content_even_when_content_is_fine():
    double = Double(_ok({"input_tokens": 9, "output_tokens": 3}, geo="us"),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", "third", max_usd=1)
    _assert_one_dispatch_full_reserve_aborted(double, output, "billing:inference_geo")


# --- malformed content after verified usage still reconciles (gpt-lc 123484) -------

@pytest.mark.parametrize("content", MALFORMED_CONTENT)
def test_malformed_content_in_bound_counts_reconcile_and_task_two_runs(content):
    """(a) verified global, in-bound counts: a task error, reconciled at the
    measured counts, not a billing abort; task 2 is dispatched."""
    usage = {"input_tokens": 120, "output_tokens": 45, "inference_geo": "global"}
    double = Double(_raw({"content": content, "usage": usage}),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", max_usd=1)
    assert len(double.calls) == 2
    assert not output["aborted"]
    row = output["detail"]["opus"][0]
    assert row["error"] == "semantic response content is malformed"
    assert row["not_run"] is None
    first, second = output["admission"]["ledger"]
    assert first["usage_verified"]
    assert first["accounted_tokens"] == 165
    assert first["accounted_usd"] == pytest.approx(_usd(120, 45))
    assert first["accounted_usd"] < first["reserved_usd"]
    assert output["admission"]["accounted_usd"] == pytest.approx(_usd(120, 45) + _usd(9, 3))


@pytest.mark.parametrize("content", MALFORMED_CONTENT)
@pytest.mark.parametrize("usage", [
    {"input_tokens": 5000, "output_tokens": 3},    # input above the byte bound
    {"input_tokens": 9, "output_tokens": 601},     # output above max_tokens
])
def test_malformed_content_over_the_reservation_aborts_before_task_two(content, usage):
    """(b) verified global, counts over the reservation: the existing
    provider_bound_violation abort fires, and task 2 is never dispatched."""
    double = Double(_raw({"content": content, "usage": {**usage, "inference_geo": "global"}}),
                    _ok({"input_tokens": 9, "output_tokens": 3}))
    output = _run(_arm(double), "first", "second", max_usd=1)
    assert len(double.calls) == 1, "task 2 was dispatched after an over-reservation"
    assert output["partial"] == "provider_bound_violation"
    assert output["aborted"] is True
    assert [r["not_run"] for r in output["detail"]["opus"]] == [
        "provider_bound_violation", "aborted"]
    (entry,) = output["admission"]["ledger"]
    assert entry["usage_verified"]
    assert entry["accounted_tokens"] == usage["input_tokens"] + usage["output_tokens"]
    assert CANARY not in json.dumps(output)



# --- the response-state table (card #2040, lab-ovh 123509; plan-review #9178) ------
# One double per row, each with budget for three tasks. The status is read
# before any body; every branch after it is total.

import http.client  # noqa: E402
import io  # noqa: E402
import urllib.error  # noqa: E402

GOOD_BODY = _ok({"input_tokens": 9, "output_tokens": 3})[2]


class _BrokenFP(io.RawIOBase):
    """An HTTPError body whose read raises, or returns ``raw``."""

    def __init__(self, raw):
        self.raw, self.reads = raw, 0

    def readable(self):
        return True

    def read(self, *args):
        self.reads += 1
        if isinstance(self.raw, BaseException):
            raise self.raw
        return self.raw


def _http_error(status, reason, body):
    return urllib.error.HTTPError("https://api.anthropic.com/v1/messages", status, reason,
                                  {}, _BrokenFP(body))


def _opener_run(monkeypatch, first):
    """Run three tasks; the first call gets ``first()``, later calls a good 200."""
    sent = []

    def open_(req, timeout=None):
        sent.append(req.full_url)
        out = first() if len(sent) == 1 else _Resp(200, "OK", GOOD_BODY)
        if isinstance(out, BaseException):
            raise out
        return out

    monkeypatch.setattr(bk._AUTH_HTTP_OPENER, "open", open_)
    output = _run(_arm(None), "first", "second", "third", max_usd=1)
    return sent, output


def _full_reserve(output):
    entry = output["admission"]["ledger"][0]
    assert not entry["usage_verified"]
    assert entry["accounted_usd"] == entry["reserved_usd"] == pytest.approx(
        _usd(_bound("first"), 600))


@pytest.mark.parametrize("exc", [
    urllib.error.URLError(ConnectionRefusedError(111, "connection refused")),
    TimeoutError("timed out"),
    ConnectionResetError(104, "connection reset"),
    http.client.RemoteDisconnected("remote end closed"),
])
def test_row_no_status_is_a_task_error_with_the_full_reserve_and_the_run_goes_on(
        monkeypatch, exc):
    sent, output = _opener_run(monkeypatch, lambda: exc)
    assert len(sent) == 3
    assert not output["aborted"]
    rows = output["detail"]["opus"]
    assert rows[0]["error"] and not rows[0]["error"].startswith("billing:")
    assert rows[0]["not_run"] is None
    assert [r["error"] for r in rows[1:]] == [None, None]
    assert output["transport_error"] is True
    _full_reserve(output)


def test_row_verified_2xx_reconciles_at_the_measured_counts(monkeypatch):
    sent, output = _opener_run(monkeypatch, lambda: _Resp(200, "OK", GOOD_BODY))
    assert len(sent) == 3
    entry = output["admission"]["ledger"][0]
    assert entry["usage_verified"]
    assert entry["accounted_usd"] == pytest.approx(_usd(9, 3))
    assert not output["aborted"]


@pytest.mark.parametrize("raw", [
    http.client.IncompleteRead(b'{"usage": {"inference_geo": "glo'),
    http.client.IncompleteRead(b'{"content": [], "usage": {"inference_geo": "global", "in', 400),
    ConnectionResetError(104, "connection reset"),
    TimeoutError("timed out"),
    OSError("read failed"),
    ValueError("unexpected"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
])
def test_row_2xx_body_read_failure_is_a_billing_abort(monkeypatch, raw):
    sent, output = _opener_run(monkeypatch, lambda: _Resp(200, "OK", raw))
    assert len(sent) == 1, "task 2 was dispatched after a broken 2xx read"
    rows = output["detail"]["opus"]
    assert rows[0]["error"] == "billing:unreadable_response (2xx body could not be read)"
    assert [r["not_run"] for r in rows] == ["aborted", "aborted", "aborted"]
    assert output["aborted"] is True
    _full_reserve(output)
    assert "glo" not in rows[0]["error"]


def test_row_2xx_close_failure_is_a_billing_abort(monkeypatch):
    sent, output = _opener_run(
        monkeypatch, lambda: _Resp(200, "OK", GOOD_BODY, close_error=OSError("close")))
    assert len(sent) == 1
    assert output["aborted"] is True
    _full_reserve(output)


def test_row_2xx_status_read_before_the_body(monkeypatch):
    seen = []

    class Ordered(_Resp):
        @property
        def status(self):
            seen.append(("status", self.reads))
            return 200

        @status.setter
        def status(self, value):
            pass

    sent, output = _opener_run(monkeypatch, lambda: Ordered(200, "OK", GOOD_BODY))
    assert seen[0] == ("status", 0), "the body was read before the status"


@pytest.mark.parametrize("make", [
    lambda: _http_error(400, "Bad Request", b'{"error": "%s"}' % CANARY.encode()),
    lambda: _http_error(400, "Bad Request", ConnectionResetError(104, "reset")),
    lambda: _http_error(400, "Bad Request", http.client.IncompleteRead(CANARY.encode())),
    lambda: _Resp(400, "Bad Request", http.client.IncompleteRead(CANARY.encode())),
])
def test_row_400_stops_the_arm_from_the_status_alone(monkeypatch, make):
    responses = []

    def first():
        responses.append(make())
        return responses[-1]

    sent, output = _opener_run(monkeypatch, first)
    assert len(sent) == 1, "task 2 was dispatched after a 400"
    rows = output["detail"]["opus"]
    assert rows[0]["error"] == "HTTP 400 Bad Request"
    assert [r["not_run"] for r in rows] == [None, "provider_refused", "provider_refused"]
    assert output["partial"] == "provider_refused"
    assert not output["aborted"]
    _full_reserve(output)
    assert CANARY not in json.dumps(output)
    body = responses[0].fp if isinstance(responses[0], urllib.error.HTTPError) else responses[0]
    assert body.reads == 0, "the 400 body was read"


@pytest.mark.parametrize("status,reason", [
    (429, "Too Many Requests"), (529, "Overloaded"), (500, "Internal Server Error"),
    (401, "Unauthorized"), (403, "Forbidden"), (404, "Not Found"), (503, "Service Unavailable"),
])
@pytest.mark.parametrize("body", [b"{}", http.client.IncompleteRead(b"x"),
                                  ConnectionResetError(104, "reset")])
def test_row_other_non_2xx_is_a_task_error_with_the_full_reserve(monkeypatch, status, reason,
                                                                 body):
    responses = []

    def first():
        responses.append(_http_error(status, reason, body))
        return responses[-1]

    sent, output = _opener_run(monkeypatch, first)
    assert len(sent) == 3
    rows = output["detail"]["opus"]
    assert rows[0]["error"] == f"HTTP {status} {reason}"
    assert [r["error"] for r in rows[1:]] == [None, None]
    assert not output["aborted"]
    assert output["partial"] is None
    _full_reserve(output)
    assert responses[0].fp.reads == 0, "a non-2xx body was read"
