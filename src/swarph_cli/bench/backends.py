"""The backend abstraction (spec §4). ``bench`` OWNS a thin, provider-agnostic
backend interface — it does NOT reuse the LLM services layer's :878x/:879x
lane map (decision #3: bench owns its own).

A backend maps ``(model_id, prompt, system) -> BackendResult`` (tokens in /
thought / out, latency, text, whether tokens are ESTIMATED). ``system``
threads to every backend (metered: ``system_instruction``; a CLI-shelling
backend would prepend it — see :class:`SubscriptionBackend`).

Ships these backends:

- :class:`MeteredGeminiBackend` — google-genai Developer API, DEFAULT for v1
  (real ``usage_metadata``: prompt/candidates/thoughts tokens). CRITICAL:
  passes ``vertexai=False`` EXPLICITLY — a ``GOOGLE_GENAI_USE_VERTEXAI=true``
  env 401s API-key auth (this exact bug bit the reference lab; see
  ``model_showdown.py::run_metered``).
- :class:`SubscriptionBackend` — a stub until a ``call_fn`` is wired. A
  string return is still ESTIMATED (``~len(text)/4``). A
  :class:`~swarph_cli.bench.claude_cli.CliResult` uses the CLI's reported
  usage (``estimated=False``). ``swarph bench`` wires ``claude -p`` when
  the ``claude`` binary is on PATH.
- :class:`RuleBackend` — in-process ``rule:<module:callable>``. No credentials.
- :class:`TypedHttpBackend` — POST to a Jev-compatible ``/v1/systemone``
  (laya-serve). No credentials; per-item latency is the HTTP round trip.
- :class:`DecisionsBackend` — POST ``/v1/decisions``. Translates a pack's
  ``{state, questions}`` body into the Decisions shape. It does not send
  the pack body unchanged.
"""
from __future__ import annotations

import http.client
import importlib
import inspect
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Optional, Protocol

from swarph_cli.http_redirect import PortInRange
from swarph_cli.redact import encode_outbound_json


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would replay the Authorization header at Location."""

    def redirect_request(self, *a, **k):
        return None


_AUTH_HTTP_OPENER = urllib.request.build_opener(_NoRedirect(), PortInRange())


@dataclass
class BackendResult:
    text: str
    tokens_in: int
    tokens_thought: int
    tokens_out: int
    latency_s: float
    estimated: bool
    error: Optional[str] = None
    usage_verified: bool = False
    transport_error: bool = False
    never_started: bool = False
    # The provider refused in a way every later attempt would repeat; the
    # runner stops this arm without a retry (#2040: an HTTP 400 from Messages).
    stop_arm: bool = False

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + (self.tokens_thought or 0) + self.tokens_out


# Native text-only Chat Completions contract. The published peak cache-miss
# prices are independent of the benchmark's mutable display-price cache.
_DEEPSEEK_PEAK = {
    "deepseek-flash": ("0.30", "1.20"),
    "deepseek-v4-flash": ("0.30", "1.20"),
    "deepseek-v4-pro": ("1.32", "3.96"),
}
DEEPSEEK_PEAK_SOURCE = "https://api-docs.deepseek.com/quick_start/pricing/ (peak cache miss)"

# Anthropic Messages (card #2040). Native endpoint only, never a proxy.
ANTHROPIC_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_PATH = "/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_PRICE_SOURCE = "swarph_shared.llm_cost (LiteLLM base input/output rate)"
# Bytes of the redacted system + prompt, plus this many tokens for the role
# and turn framing the API adds around two text fields.
_ANTHROPIC_FRAMING = 1024
# Every request pins standard ("global") routing. Omitting inference_geo uses
# the workspace default, and "us" is billed at 1.1x on every token category
# for Claude 4.6+; the llm_cost row prices neither. A reply whose
# usage.inference_geo is not "global" is refused.
ANTHROPIC_INFERENCE_GEO = "global"
# Above this the input bound is refused: some models price a long prompt at a
# higher tier than the base row this arm reserves at.
_ANTHROPIC_INPUT_CEILING = 100_000


@dataclass(frozen=True)
class BoundedAttempt:
    input_limit: int
    output_limit: int  # Includes reasoning, not just the visible answer.
    prices: tuple[Decimal, Decimal]  # USD per 1M tokens: (input, generated)
    send: Callable[[], BackendResult]
    source: str = DEEPSEEK_PEAK_SOURCE

    def cost(self, tokens_in: int, generated: int) -> Decimal:
        return (tokens_in * self.prices[0] + generated * self.prices[1]) / 1_000_000


class Backend(Protocol):
    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        ...

    def missing_creds(self) -> list[str]:
        """-> human-readable names of missing REQUIRED credentials, e.g.
        ``["GEMINI_API_KEY (or GOOGLE_API_KEY)"]``. Empty = ready to dispatch.
        Checked by :func:`swarph_cli.bench.runner.preflight` BEFORE any
        network call, so a missing key surfaces as one clear warning instead
        of a mid-run 401 traceback."""
        ...


def estimate_tokens(text: Optional[str]) -> int:
    """Rough ~4-chars/token estimate for backends that report no usage
    metadata (ported from the reference ``_est_tokens``)."""
    return max(1, round(len(text or "") / 4))


class MeteredGeminiBackend:
    KIND = "semantic"
    egress = "external"
    """google-genai Developer API — the v1 DEFAULT metered backend. Real
    ``usage_metadata`` (prompt/candidates/thoughts token counts), pennies per
    call, no subscription-quota throttling.

    ``google-genai`` is imported LAZILY (inside :meth:`generate`, not at
    module import time) so importing :mod:`swarph_cli.bench.backends` never
    requires the dependency unless the metered backend is actually used —
    consistent with swarph-cli's dependency-light-core-paths convention
    (``[mcp]``/``[gateway]``/``[service]`` extras).
    """

    #: env vars checked (in order) when no api_key is passed to __init__.
    ENV_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")

    def __init__(self, api_key: Optional[str] = None):
        self._api_key = api_key

    def missing_creds(self) -> list[str]:
        if self._api_key:
            return []
        if any(os.environ.get(v) for v in self.ENV_VARS):
            return []
        return [f"{self.ENV_VARS[0]} (or {self.ENV_VARS[1]})"]

    def credentials_ok(self) -> bool:
        return not self.missing_creds()

    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=0.0, estimated=False,
                error=f"google-genai not installed: {exc} "
                      f"(pip install swarph-cli[bench] or `pip install google-genai`)",
            )
        api_key = self._api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=0.0, estimated=False,
                error="no API key: set GEMINI_API_KEY (or GOOGLE_API_KEY)",
            )
        t0 = time.time()
        try:
            # vertexai=False EXPLICITLY: if GOOGLE_GENAI_USE_VERTEXAI=true is
            # set in the environment, Vertex rejects API-key auth with a 401.
            # This is not optional — it's the exact bug that bit swarph-news.
            client = genai.Client(api_key=api_key, vertexai=False)
            cfg = types.GenerateContentConfig(system_instruction=system) if system else None
            resp = client.models.generate_content(model=model_id, contents=prompt, config=cfg)
        except Exception as exc:  # provider/network errors surface, not swallow silently
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=round(time.time() - t0, 2), estimated=False, error=str(exc),
            )
        latency_s = round(time.time() - t0, 2)
        usage = getattr(resp, "usage_metadata", None)
        return BackendResult(
            text=getattr(resp, "text", "") or "",
            tokens_in=(usage.prompt_token_count or 0) if usage else 0,
            tokens_thought=(getattr(usage, "thoughts_token_count", 0) or 0) if usage else 0,
            tokens_out=(usage.candidates_token_count or 0) if usage else 0,
            latency_s=latency_s,
            estimated=False,
        )


class MeteredMistralBackend:
    KIND = "semantic"
    egress = "external"
    """Mistral AI's own API — the fifth bench lane (card #323).

    WHY THIS EXISTS: ``swarph bench`` could already PRICE mistral (90
    mistral/devstral entries in ``data/llm_prices.json``, including
    ``mistral-medium-3-5`` and ``devstral-small``) and had no way to CALL it.
    The cost half of the question was answerable and the quality half was not
    reachable at all — the number was available, the measurement was not.

    Shaped deliberately like :class:`MeteredGeminiBackend`: lazy import inside
    :meth:`generate`, credentials checked by :meth:`missing_creds` BEFORE any
    network call, and provider/network errors returned in ``BackendResult.error``
    rather than raised — a failed arm must not abort a multi-arm run, and it must
    not silently score as an empty answer either.

    >>> ``tokens_thought`` IS REPORTED AS 0 AND ``estimated`` STAYS False. <<<
    That pair is a deliberate, honest claim and not an oversight: Mistral's chat
    completions return ``usage`` with prompt/completion counts only — there is no
    thinking-token field to read. So the in/out numbers are MEASURED (estimated
    False) while thought is genuinely ABSENT rather than estimated-as-zero. A
    reader comparing lanes must not mistake "this provider does not report it"
    for "this model did no thinking"; the runner should surface thought as
    unavailable for this backend rather than as a zero it can average.
    """

    #: env var checked when no api_key is passed to __init__.
    ENV_VARS = ("MISTRAL_API_KEY",)

    def __init__(self, api_key: Optional[str] = None):
        self._api_key = api_key

    def missing_creds(self) -> list[str]:
        if self._api_key or any(os.environ.get(v) for v in self.ENV_VARS):
            return []
        return [self.ENV_VARS[0]]

    def credentials_ok(self) -> bool:
        return not self.missing_creds()

    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        try:
            from mistralai import Mistral
        except ImportError as exc:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=0.0, estimated=False,
                error=f"mistralai not installed: {exc} "
                      f"(pip install swarph-cli[mistral] or `pip install mistralai`)",
            )
        api_key = self._api_key or os.environ.get("MISTRAL_API_KEY")
        if not api_key:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=0.0, estimated=False,
                error="no API key: set MISTRAL_API_KEY",
            )
        # system threads as a leading system message — Mistral has no separate
        # system_instruction field, so this is the provider-shaped equivalent of
        # the Gemini backend's `system_instruction`, NOT a prompt-prepend hack.
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        t0 = time.time()
        try:
            resp = Mistral(api_key=api_key).chat.complete(model=model_id, messages=messages)
        except Exception as exc:   # surface, never swallow — a silent empty answer
            return BackendResult(  # would score as a wrong answer rather than a failure
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=round(time.time() - t0, 2), estimated=False, error=str(exc),
            )
        latency_s = round(time.time() - t0, 2)
        usage = getattr(resp, "usage", None)
        choices = getattr(resp, "choices", None) or []
        text = ""
        if choices:
            text = getattr(getattr(choices[0], "message", None), "content", "") or ""
        return BackendResult(
            text=text,
            tokens_in=(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0,
            tokens_thought=0,          # not reported by this provider — see class docstring
            tokens_out=(getattr(usage, "completion_tokens", 0) or 0) if usage else 0,
            latency_s=latency_s,
            estimated=False,
        )


def normalize_judge_action(text: str) -> str:
    """BUY or SKIP, after trimming and uppercasing. Anything else is ABSTAIN."""
    try:
        action = str(json.loads(text).get("action", "")).strip().upper()
    except Exception:
        return "ABSTAIN"
    return action if action in ("BUY", "SKIP") else "ABSTAIN"


class SubscriptionBackend:
    KIND = "semantic"
    egress = "external"
    """STUB/interface-only backend for a $0 subscription path (e.g. a node's
    own CLI/OIDC lane). Deliberately NOT coupled to the reference stack's
    :878x/:879x lane map (decision #3) — a caller supplies ``call_fn`` to
    wire an actual subscription transport; without one, every call fails
    clearly rather than silently degrading.

    Token counts are ALWAYS estimated (``estimated=True``) — subscription
    CLIs commonly emit no usage metadata at all. This is UNVERIFIED against
    any live subscription provider; it exists so ``bench`` has a second
    backend shape to validate against without hardcoding a real one.
    """

    def __init__(self, call_fn: Optional[Callable[[str, str, str], str]] = None,
                 route_check: Optional[Callable[[], Optional[str]]] = None):
        # call_fn(model_id, prompt, system) -> raw response text
        self._call_fn = call_fn
        # route_check() -> None or a refusal label; the runner calls it before a capped
        # claude arm's first launch (#2039). Without one, a capped claude arm is refused.
        self.route_check = route_check

    def missing_creds(self) -> list[str]:
        """Not env-checkable (the credential is a node's own CLI/OIDC
        session, which varies per deployment) — per decision, this FLAGS
        rather than hard-checks: no ``call_fn`` wired means there is no
        transport at all, which the preflight treats the same as a missing
        credential so it's skipped with a clear reason instead of erroring
        mid-run."""
        if self._call_fn is None:
            return ["subscription CLI/OIDC auth (not env-checkable; no call_fn wired — stub backend)"]
        return []

    def credentials_ok(self) -> bool:
        return not self.missing_creds()

    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        if self._call_fn is None:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=0.0, estimated=True,
                error="SubscriptionBackend is a stub — no call_fn wired for a real "
                      "$0 subscription transport",
            )
        t0 = time.time()
        try:
            raw = self._call_fn(model_id, prompt, system)
        except Exception as exc:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=round(time.time() - t0, 2), estimated=True, error=str(exc),
            )
        latency_s = round(time.time() - t0, 2)
        if raw is None or isinstance(raw, str):
            text = raw or ""
            return BackendResult(
                text=text,
                tokens_in=estimate_tokens(prompt),
                tokens_thought=0,
                tokens_out=estimate_tokens(text),
                latency_s=latency_s,
                estimated=True,
            )
        # CliResult from claude_cli: real usage, and the billing/rate-limit error
        # is the result, not an exception. An error discards the answer text.
        err = getattr(raw, "error", None)
        text = "" if err else (getattr(raw, "text", "") or "")
        return BackendResult(
            text=text,
            tokens_in=int(getattr(raw, "tokens_in", 0) or 0),
            tokens_thought=0,
            tokens_out=int(getattr(raw, "tokens_out", 0) or 0),
            latency_s=latency_s,
            estimated=False,
            error=err,
            never_started=bool(getattr(raw, "never_started", False)),
        )


def _load_rule(spec: str) -> Callable[..., Any]:
    """``module:callable`` -> the callable. The module path uses dots; the
    callable name is the segment after the last colon."""
    mod_name, sep, fn_name = spec.rpartition(":")
    if not sep or not mod_name or not fn_name:
        raise ValueError(f"rule model id must be module:callable, got {spec!r}")
    fn = getattr(importlib.import_module(mod_name), fn_name)
    if not callable(fn):
        raise TypeError(f"{spec} is not callable")
    return fn


def _rule_subject(prompt: str) -> Any:
    """A JSON bench prompt is the systemone template. The rule sees its
    ``state`` (the item), not the question text. A plain prompt is unchanged.
    """
    try:
        parsed = json.loads(prompt) if isinstance(prompt, str) else None
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and "state" in parsed:
        return parsed["state"]
    return prompt


def _call_rule(fn: Callable[..., Any], prompt: Any, system: str) -> Any:
    params = inspect.signature(fn).parameters
    if len(params) >= 2:
        return fn(prompt, system)
    return fn(prompt)


def _request_body(prompt: str, system: str) -> dict:
    """The POST body for ``/v1/systemone``.

    A prompt that is itself a JSON object with ``state`` and ``questions``
    is sent unchanged. That is how a pack carries a pre-registered template
    (question type, instructions, criteria) without this backend inventing
    them. Anything else is wrapped as one choice question whose instructions
    are the prompt. That wrapper has no criteria, so a live laya-serve
    rejects it; the gold packs must send the JSON form.
    """
    try:
        parsed = json.loads(prompt) if isinstance(prompt, str) else None
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and "state" in parsed and "questions" in parsed:
        return parsed
    return {
        "state": {"system": system, "prompt": prompt},
        "questions": {
            "answer": {"type": "choice", "instructions": prompt},
        },
    }


def _systemone_url(model_id: str) -> str:
    url = (model_id or "").strip()
    if not url:
        raise ValueError("typed-http model id is empty")
    if url.rstrip("/").endswith("/v1/systemone"):
        return url.rstrip("/")
    return url.rstrip("/") + "/v1/systemone"


# Frozen on card #941 (lab-ovh msg 48915): the verdict uses 0.50 only.
_NOUL_THRESHOLD = 0.50


def _noul_question(body: dict) -> Optional[dict]:
    questions = body.get("questions") if isinstance(body, dict) else None
    if not isinstance(questions, dict):
        return None
    named = questions.get("answer")
    if isinstance(named, dict) and named.get("type") == "noul":
        return named
    for block in questions.values():
        if isinstance(block, dict) and block.get("type") == "noul":
            return block
    return None


def _noul_labels(question: Optional[dict]) -> tuple[str, str]:
    """Positive and negative labels named on the template.

    ``labels.true`` / ``labels.false`` when the pack set them. Otherwise the
    frozen S1 pair YES / NO (msg 48915: P(true) >= 0.50 -> YES).
    """
    labels = {}
    if isinstance(question, dict) and isinstance(question.get("labels"), dict):
        labels = question["labels"]
    pos = labels.get("true")
    neg = labels.get("false")
    return (
        str(pos) if pos is not None else "YES",
        str(neg) if neg is not None else "NO",
    )


def _typed_value(payload: dict, request: Optional[dict] = None,
                 threshold: Optional[float] = None) -> tuple[Any, Optional[float]]:
    """Pull the typed answer out of a Jev /v1/systemone response.

    Prefers the question named ``answer``; otherwise the first question.
    ``choice``, ``noul``, ``yes``, then ``score``. A ``noul`` value is
    P(true): >= 0.50 maps to the template's positive label, below that to
    the negative. The raw probability is returned alongside the label.
    Choice and score are returned as the server sent them.
    """
    answers = payload.get("answers")
    if not isinstance(answers, dict) or not answers:
        raise ValueError("systemone response has no answers")
    block = answers.get("answer")
    if not isinstance(block, dict):
        block = next(iter(answers.values()))
    if not isinstance(block, dict):
        raise ValueError("systemone answer is not an object")
    for key in ("choice", "noul", "yes", "score"):
        if key in block and block[key] is not None:
            if key == "noul":
                p_true = float(block[key])
                pos, neg = _noul_labels(_noul_question(request or {}))
                cut = _NOUL_THRESHOLD if threshold is None else threshold
                label = pos if p_true >= cut else neg
                return label, p_true
            return block[key], None
    raise ValueError("systemone answer has no choice, noul, yes, or score")


class RuleBackend:
    KIND = "typed"
    egress = "local"
    """In-process callable. ``model_id`` is ``module:callable``.

    The callable receives ``(prompt, system)`` when it takes two arguments,
    otherwise ``(prompt)``. A JSON prompt with ``state`` is unwrapped first:
    the callable sees that state, not the template. Its return value is the
    categorical label. No credentials. Latency is the call itself.
    """

    def missing_creds(self) -> list[str]:
        return []

    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        t0 = time.perf_counter()
        try:
            label = _call_rule(_load_rule(model_id), _rule_subject(prompt), system)
            text = json.dumps({"answer": label})
        except Exception as exc:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=round(time.perf_counter() - t0, 6),
                estimated=False, error=str(exc),
            )
        return BackendResult(
            text=text,
            tokens_in=0,
            tokens_thought=0,
            tokens_out=0,
            latency_s=round(time.perf_counter() - t0, 6),
            estimated=False,
        )


class SignalBackend(RuleBackend):
    """Deterministic signal arm (#213). ``model_id`` is ``module:callable``.

    Same call as :class:`RuleBackend`: no credentials, no network, the
    callable's return value is the categorical label. The runner scores a
    ``signal:`` arm with the robust date-grouped scorer, not mean distance.
    """


class TypedHttpBackend:
    KIND = "typed"
    """POST a bench item to a Jev-compatible ``/v1/systemone`` server.

    ``model_id`` is the server base (``http://127.0.0.1:<port>``) or a full
    ``.../v1/systemone`` URL. A prompt that is a JSON object with ``state``
    and ``questions`` is the POST body, unchanged — that is the pre-registered
    template. No API key is read or sent. Latency is the round trip.
    A ``noul`` answer is P(true): >= 0.50 becomes the template's positive
    label and below 0.50 the negative. The raw P(true) stays in the result
    text. Choice answers are the server's label, unthresholded.
    """

    def missing_creds(self) -> list[str]:
        return []

    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        t0 = time.perf_counter()
        try:
            endpoint = _systemone_url(model_id)
            body = _request_body(prompt, system)
            req = urllib.request.Request(
                endpoint,
                data=encode_outbound_json(body, caller="bench.SystemOneBackend.generate"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
            payload = json.loads(raw.decode() or "{}")
            if not isinstance(payload, dict):
                raise ValueError("systemone response is not an object")
            label, p_true = _typed_value(payload, body)
            rendered = {"answer": label}
            if p_true is not None:
                rendered["p_true"] = p_true
            text = json.dumps(rendered)
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        except Exception as exc:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=round(time.perf_counter() - t0, 6),
                estimated=False, error=str(exc),
            )
        return BackendResult(
            text=text,
            tokens_in=int(usage.get("input_tokens") or 0),
            tokens_thought=0,
            tokens_out=int(usage.get("output_tokens") or 0),
            latency_s=round(time.perf_counter() - t0, 6),
            estimated=False,
        )


def _dig(payload: dict, dotted: str):
    cur: Any = payload
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _redact(text: str, secrets: list[tuple[str, str, str]]) -> str:
    """Replace the exact key and ``<scheme> <key>`` with ``<redacted:ENVNAME>``."""
    if not text:
        return text
    for value, envname, scheme in secrets:
        if not value:
            continue
        if scheme:
            text = text.replace(f"{scheme} {value}", f"<redacted:{envname}>")
        text = text.replace(value, f"<redacted:{envname}>")
    return text


class HttpBackend:
    """Authenticated HTTP arm. typed-http is the no-auth typed case of this shape.

    The key is read from the named env var at dispatch and placed only in the
    declared header. A non-2xx error is ``HTTP <status> <reason>`` and never
    the response body.
    """

    def __init__(self, *, name: str, kind: str, base_url: str, path: str,
                 auth: Optional[dict] = None, usage: Optional[dict] = None,
                 price: Optional[dict] = None, egress: str = "external",
                 noul_threshold: Optional[float] = None, transport=None,
                 model: Optional[str] = None, max_output_tokens: int = 512,
                 thinking: bool = False):
        self.name = name
        self.KIND = kind
        self.base_url = base_url.rstrip("/")
        self.path = path
        self.auth = auth
        self.usage = usage or {}
        self.price = price
        self.egress = egress
        self.noul_threshold = noul_threshold
        self.transport = transport
        self.calls = 0
        self.model = model
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 393216:
            raise ValueError("max_output_tokens must be an integer from 1 to 393216")
        if type(thinking) is not bool:
            raise ValueError("thinking must be true or false")
        self.max_output_tokens = max_output_tokens
        self.thinking = thinking
        self._anthropic_pinned: dict[str, Optional[tuple[Decimal, Decimal]]] = {}

    def is_anthropic(self) -> bool:
        return (self.KIND == "semantic" and self.base_url == ANTHROPIC_BASE_URL
                and self.path == ANTHROPIC_PATH)

    def _anthropic_auth_ok(self) -> bool:
        auth = self.auth or {}
        return (str(auth.get("header") or "").lower() == "x-api-key"
                and not auth.get("scheme") and bool(auth.get("env")))

    def anthropic_prices(self, model: str) -> Optional[tuple[Decimal, Decimal]]:
        """USD per 1M tokens from ``swarph_shared.llm_cost``, pinned per model.

        Read once per arm and model, so every attempt in a run reserves and
        reconciles at the same rate. No row, a failed price read, or a
        non-finite rate is None: the arm is then unpriced, and a capped run
        does not admit it.
        """
        if model not in self._anthropic_pinned:
            self._anthropic_pinned[model] = _llm_cost_prices(model)
        return self._anthropic_pinned[model]

    def supports_bounded_attempt(self, model_id: str) -> bool:
        if self.is_anthropic():
            model = self.model or ""
            return (bool(model) and self._anthropic_auth_ok()
                    and self.anthropic_prices(model) is not None)
        return (
            self.KIND == "semantic" and self.base_url == "https://api.deepseek.com"
            and self.path in {"/chat/completions", "/v1/chat/completions"}
            and (self.model or model_id) in _DEEPSEEK_PEAK
        )

    def _messages_body(self, prompt: str, system: str) -> dict:
        """POST /v1/messages. max_tokens bounds the answer and the thinking.

        Thinking, when on, is exactly ``{"type": "adaptive"}``. No
        ``budget_tokens`` (current models reject it) and no ``cache_control``
        anywhere, so the response must report no cache tokens.
        ``inference_geo`` is always ``"global"``, the standard-price routing.
        """
        body = {
            "model": self.model,
            "max_tokens": self.max_output_tokens,
            "inference_geo": ANTHROPIC_INFERENCE_GEO,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            body["system"] = system
        if self.thinking:
            body["thinking"] = {"type": "adaptive"}
        return body

    def _anthropic_wire(self, prompt: str, system: str) -> tuple[dict, bytes, int]:
        body = self._messages_body(prompt, system)
        raw = encode_outbound_json(body, caller="bench.HttpBackend.generate")
        wire = json.loads(raw)
        if (set(wire) != set(body)
                or any(wire.get(k) != body[k]
                       for k in ("model", "max_tokens", "thinking", "inference_geo")
                       if k in body)):
            raise ValueError("outbound scrub changed bounded generation controls")
        # A token is at least one byte of the text it encodes, so the UTF-8
        # size of the strings the server tokenizes bounds their token count.
        # Count the *redacted* strings, as sent.
        texts = [wire.get("system") or ""] + [m["content"] for m in wire["messages"]]
        size = _ANTHROPIC_FRAMING + sum(len(t.encode("utf-8")) for t in texts)
        return body, raw, size

    def _chat_body(self, model_id: str, prompt: str, system: str) -> dict:
        body = {
            "model": self.model or model_id or self.name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        }
        if self.supports_bounded_attempt(model_id):
            body.update(max_tokens=self.max_output_tokens,
                        thinking={"type": "enabled" if self.thinking else "disabled"})
        return body

    def bounded_attempt(self, model_id: str, prompt: str, system: str) -> Optional[BoundedAttempt]:
        if not self.supports_bounded_attempt(model_id):
            return None
        if self.is_anthropic():
            body, raw, size = self._anthropic_wire(prompt, system)
            if size > _ANTHROPIC_INPUT_CEILING:
                return None
            return BoundedAttempt(size, self.max_output_tokens, self.anthropic_prices(self.model),
                                  lambda: self._send(body, raw, anthropic=True),
                                  source=ANTHROPIC_PRICE_SOURCE)
        body = self._chat_body(model_id, prompt, system)
        raw = encode_outbound_json(body, caller="bench.HttpBackend.generate")
        wire = json.loads(raw)
        if any(wire.get(k) != body[k] for k in ("model", "max_tokens", "thinking")):
            raise ValueError("outbound scrub changed bounded generation controls")
        # V4/V4.1 byte-level BPE only combines bytes. The shipped templates for
        # two text messages add less than 256 bytes (roles, BOS, effort prefix).
        # Count the *redacted* strings the server will actually tokenize.
        size = 256 + sum(len(msg["content"].encode("utf-8")) for msg in wire["messages"])
        prices = tuple(Decimal(p) for p in _DEEPSEEK_PEAK[body["model"]])
        return BoundedAttempt(size, self.max_output_tokens, prices,
                              lambda: self._send(body, raw, deepseek=True))

    def missing_creds(self) -> list[str]:
        if not self.auth:
            return []
        env = self.auth.get("env") or ""
        if not os.environ.get(env):
            return [f"{env} (provider {self.name})"]
        return []

    def secrets(self) -> list[tuple[str, str, str]]:
        if not self.auth:
            return []
        env = self.auth.get("env") or ""
        value = os.environ.get(env) or ""
        if not value:
            return []
        return [(value, env, self.auth.get("scheme") or "")]

    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        attempt = self.bounded_attempt(model_id, prompt, system)
        if attempt is not None:
            return attempt.send()
        if self.is_anthropic():
            # Unpriced (no cap admits it) or over the input ceiling. The body
            # still pins max_tokens; the ceiling is never sent past.
            body, raw, size = self._anthropic_wire(prompt, system)
            if size > _ANTHROPIC_INPUT_CEILING:
                return BackendResult("", 0, 0, 0, 0.0, False,
                                     error=f"input bound {size} exceeds {_ANTHROPIC_INPUT_CEILING}")
            return self._send(body, raw, anthropic=True)
        body = (_request_body(prompt, system) if self.KIND == "typed"
                else self._chat_body(model_id, prompt, system))
        return self._send(body)

    def _send(self, body: dict, raw_body: Optional[bytes] = None, *,
              deepseek: bool = False, anthropic: bool = False) -> BackendResult:
        t0 = time.perf_counter()
        secrets = self.secrets()
        native = deepseek or anthropic
        try:
            endpoint = self.base_url + self.path
            headers = {"Content-Type": "application/json"}
            if self.auth:
                env = self.auth["env"]
                value = os.environ.get(env) or ""
                scheme = self.auth.get("scheme") or ""
                token = f"{scheme} {value}".strip() if scheme else value
                headers[self.auth["header"]] = token
            if anthropic:
                headers["anthropic-version"] = ANTHROPIC_VERSION
            if raw_body is None:
                raw_body = encode_outbound_json(body, caller="bench.HttpBackend.generate")
            self.calls += 1
            if anthropic:
                # The status is read before any body read; every branch after
                # it is total. An exception before a status exists falls to
                # the except below: a task error, the reservation kept.
                if self.transport is not None:
                    status, reason, raw = self.transport(endpoint, headers, raw_body)
                    response = _ReadBytes(raw)
                else:
                    status, reason, response = _anthropic_open(endpoint, raw_body, headers)
                return _anthropic_after_status(status, reason, response, secrets, t0)
            if self.transport is not None:
                status, reason, raw = self.transport(endpoint, headers, raw_body)
            else:
                req = urllib.request.Request(
                    endpoint, data=raw_body, headers=headers, method="POST")
                try:
                    with _AUTH_HTTP_OPENER.open(req, timeout=60) as resp:
                        status, reason, raw = resp.status, resp.reason, resp.read()
                except urllib.error.HTTPError as exc:
                    status, reason, raw = exc.code, exc.reason, exc.read()
            if status < 200 or status >= 300:
                return BackendResult(
                    text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                    latency_s=round(time.perf_counter() - t0, 6),
                    estimated=False, error=("rate_limit" if deepseek and status == 429 else
                                            _redact(f"HTTP {status} {reason}", secrets)))
            payload = (json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_json)
                       if native else json.loads(raw.decode() or "{}"))
            if not isinstance(payload, dict):
                raise ValueError("response is not an object")
            if deepseek:
                return _deepseek_result(payload, secrets, round(time.perf_counter() - t0, 6))
            if self.KIND == "typed":
                label, p_true = _typed_value(payload, body, self.noul_threshold)
                rendered = {"answer": label}
                if p_true is not None:
                    rendered["p_true"] = p_true
                text = json.dumps(rendered)
                in_path = self.usage.get("in") or "usage.input_tokens"
                out_path = self.usage.get("out") or "usage.output_tokens"
            else:
                choices = payload.get("choices") or []
                message = (choices[0].get("message") or {}) if choices else {}
                text = message.get("content") or ""
                if not text:
                    raise ValueError("semantic response has no content")
                in_path = self.usage.get("in") or "usage.prompt_tokens"
                out_path = self.usage.get("out") or "usage.completion_tokens"
            tin = _dig(payload, in_path)
            tout = _dig(payload, out_path)
            text = _redact(text, secrets)
        except Exception as exc:
            transport_error = native and isinstance(exc, (OSError, http.client.HTTPException))
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=round(time.perf_counter() - t0, 6),
                estimated=False, error=_redact(str(exc), secrets) or ("transport_error" if transport_error else ""),
                transport_error=transport_error)
        return BackendResult(
            text=text,
            tokens_in=int(tin or 0),
            tokens_thought=0,
            tokens_out=int(tout or 0),
            latency_s=round(time.perf_counter() - t0, 6),
            estimated=tin is None or tout is None,
        )


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in provider JSON")
        result[key] = value
    return result


def _invalid_json(_):
    raise ValueError("nonfinite constant in provider JSON")


def _deepseek_result(payload: dict, secrets, latency: float) -> BackendResult:
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError("expected one provider choice")
    message = choices[0].get("message")
    if not isinstance(message, dict) or "content" not in message:
        raise ValueError("provider choice has no message content")
    content, reasoning = message["content"], message.get("reasoning_content")
    if any(value is not None and not isinstance(value, str) for value in (content, reasoning)):
        raise ValueError("non-text provider message")
    text = _redact(content or "", secrets)
    # Custom usage paths are not a trustworthy refund authority.
    tin = _dig(payload, "usage.prompt_tokens")
    generated = _dig(payload, "usage.completion_tokens")
    total = _dig(payload, "usage.total_tokens")
    usage = payload.get("usage")
    details = usage.get("completion_tokens_details", {}) if isinstance(usage, dict) else None
    thought = details.get("reasoning_tokens", 0) if isinstance(details, dict) else None
    verified = (all(type(n) is int and n >= 0 for n in (tin, generated, total, thought))
                and tin > 0 and thought <= generated and total == tin + generated
                and (generated > 0 or not (content or reasoning)))
    if not verified:
        tin = generated = thought = 0
    return BackendResult(text, tin, thought, generated - thought, latency, not verified,
                         error=None if text else "semantic response has no content",
                         usage_verified=verified)


def _llm_cost_prices(model: str) -> Optional[tuple[Decimal, Decimal]]:
    """(input, output) USD per 1M tokens from the mesh's one price base (#426).

    ``PriceRow`` is USD per token; ``BoundedAttempt`` wants USD per 1M. Only
    the bare id and LiteLLM's ``anthropic/`` spelling are first-party rows;
    Bedrock and Vertex rows are partner prices and are not consulted.
    """
    try:
        from swarph_shared import llm_cost
        base = llm_cost.fetch_price_base()
    except Exception:
        return None
    row = base.get(model) or base.get(f"anthropic/{model}")
    if row is None:
        return None
    try:
        prices = tuple(Decimal(repr(float(rate))) * 1_000_000 for rate in (row.input, row.output))
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not all(p.is_finite() and p > 0 for p in prices):
        return None
    return prices


_ANTHROPIC_CACHE_FIELDS = ("cache_creation_input_tokens", "cache_read_input_tokens")


class _ReadBytes:
    """A transport double's body, read through the same interface as a response."""

    def __init__(self, raw):
        self._raw = raw

    def read(self):
        return self._raw

    def close(self):
        pass


def _anthropic_open(endpoint: str, raw_body: bytes, headers: dict):
    """POST and return ``(status, reason, response)`` without reading the body.

    urllib raises ``HTTPError`` for a non-2xx; its ``code`` is the status and
    it is the response. Any other exception means no status is known, and
    propagates to the caller's no-status path.
    """
    req = urllib.request.Request(endpoint, data=raw_body, headers=headers, method="POST")
    try:
        resp = _AUTH_HTTP_OPENER.open(req, timeout=60)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.reason, exc
    try:
        return resp.status, resp.reason, resp
    except BaseException:
        _close_quietly(resp)
        raise


def _close_quietly(response) -> None:
    try:
        response.close()
    except Exception:
        pass


def _anthropic_after_status(status, reason, response, secrets, t0: float) -> BackendResult:
    """One total handler per status class (card #2040 response-state table).

    - 2xx: read, parse, verify routing and usage, then content. Any failure
      before verification completes, the body read included, is a billing
      refusal: the whole reservation kept and the run stopped.
    - 400: decided from the status alone; the body is never read. The arm
      stops, because every later task would get the same 400.
    - any other status (429, 529, 5xx, 401, ...): the body is never read; a
      task error with the whole reservation kept.
    No error text carries the body.
    """
    def latency():
        return round(time.perf_counter() - t0, 6)

    if type(status) is int and 200 <= status < 300:
        try:
            raw = response.read()
            response.close()
        except Exception:
            _close_quietly(response)
            return _billing_refusal(latency(), "unreadable_response (2xx body could not be read)")
        try:
            return _anthropic_2xx(raw, secrets, latency())
        except Exception:
            # _anthropic_2xx handles every shape it knows. Anything else is an
            # unverified 2xx: refuse it rather than let the next task go.
            return _billing_refusal(latency(), "unreadable_response (2xx could not be settled)")
    _close_quietly(response)
    try:
        error = _redact(f"HTTP {status} {reason}", secrets)
    except Exception:
        error = "HTTP error"
    return BackendResult("", 0, 0, 0, latency(), False, error=error, stop_arm=status == 400)


def _billing_refusal(latency: float, reason: str) -> BackendResult:
    """A 2xx the reservation cannot be settled against.

    ``billing:`` is the runner's abort path: the attempt keeps its whole
    reservation (usage is not verified) and no later task is dispatched.
    The reason never carries response content.
    """
    return BackendResult("", 0, 0, 0, latency, True, error=f"billing:{reason}")


def _anthropic_2xx(raw, secrets, latency: float) -> BackendResult:
    """Parse and settle a 2xx body that was read in full. Only called from the
    total 2xx handler in :func:`_anthropic_after_status`."""
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_json)
    except Exception:
        return _billing_refusal(latency, "unreadable_response (2xx body is not JSON)")
    if not isinstance(payload, dict):
        return _billing_refusal(latency, "unreadable_response (2xx body is not an object)")
    return _anthropic_result(payload, secrets, latency)


def _anthropic_result(payload: dict, secrets, latency: float) -> BackendResult:
    """Settle a parsed 2xx: routing, then usage, then cache, ONLY THEN content.

    Content is read last so a malformed answer cannot hide an unpriced
    routing or an unreadable usage block.
    """
    usage = payload.get("usage")
    if not isinstance(usage, dict) or usage.get("inference_geo") != ANTHROPIC_INFERENCE_GEO:
        # No usage object, or routing missing, null, "us" or anything else:
        # the routing the reservation priced is not proven.
        return _billing_refusal(latency, "inference_geo (only global routing is priced)")
    tin, generated = usage.get("input_tokens"), usage.get("output_tokens")
    # output_tokens already includes thinking; this API reports no split.
    if not (all(type(n) is int and n >= 0 for n in (tin, generated)) and tin > 0):
        return _billing_refusal(latency, "unreadable_usage (input/output tokens)")
    cache = [usage.get(field) for field in _ANTHROPIC_CACHE_FIELDS]
    if any(value is not None and (type(value) is not int or value != 0) for value in cache):
        # No cache_control is sent, so the reservation priced no cache tier.
        return _billing_refusal(latency, "cache_tokens (no cache tier is priced)")
    # Routing and usage are verified: the attempt is priced. A content shape
    # problem from here on is a task error, not a billing one, and carries
    # no content.
    content = payload.get("content")
    if (not isinstance(content, list) or not all(isinstance(b, dict) for b in content)
            or not all(isinstance(b.get("text"), str)
                       for b in content if b.get("type") == "text")):
        return BackendResult("", tin, 0, generated, latency, False,
                             error="semantic response content is malformed",
                             usage_verified=True)
    text = _redact("".join(b["text"] for b in content if b.get("type") == "text"), secrets)
    if text and generated == 0:
        return _billing_refusal(latency, "unreadable_usage (text with zero output tokens)")
    return BackendResult(text, tin, 0, generated, latency, False,
                         error=None if text else "semantic response has no content",
                         usage_verified=True)


# The Decisions endpoint documents one model. ``provider:openai`` puts the
# registry name in model_id, so the model is not taken from that string.
_DECISIONS_MODEL = "gpt-6-luna"
_PREDICATE_TYPES = {"noul", "yes", "yes-no", "predicate"}


def decisions_shape_error(body: Any) -> Optional[str]:
    """Why a POST /v1/decisions body is not the documented shape, or None.

    A double more permissive than the real API hid live failures before
    (#1077 / #1078). This is the check that double applies.
    """
    if not isinstance(body, dict):
        return "body is not an object"
    questions = body.get("questions")
    if not isinstance(questions, list):
        return "questions is not a list"
    for i, question in enumerate(questions):
        if not isinstance(question, dict):
            return f"questions[{i}] is not an object"
        for field in ("name", "type", "instructions"):
            value = question.get(field)
            if not isinstance(value, str) or not value.strip():
                return f"questions[{i}] lacks {field}"
        qtype = question.get("type")
        if qtype == "predicate" and ("choices" in question or "levels" in question):
            return f"questions[{i}] is a predicate carrying choices or levels"
        if qtype == "score":
            levels = question.get("levels")
            if not isinstance(levels, list) or not levels:
                return f"questions[{i}] is a score without levels"
            for j, level in enumerate(levels):
                if (not isinstance(level, dict)
                        or not isinstance(level.get("label"), str)
                        or not level["label"]
                        or not isinstance(level.get("description"), str)):
                    return (
                        f"questions[{i}].levels[{j}] is not "
                        "{label, description}")
            continue
        if qtype != "choice":
            continue
        choices = question.get("choices")
        if not isinstance(choices, list) or not choices:
            return f"questions[{i}] is a choice without choices"
        for j, choice in enumerate(choices):
            if (not isinstance(choice, dict)
                    or not isinstance(choice.get("value"), str)
                    or not choice["value"]
                    or not isinstance(choice.get("description"), str)):
                return (
                    f"questions[{i}].choices[{j}] is not "
                    "{value, description}")
    return None


class StrictDecisionsDouble:
    """Fake POST /v1/decisions. A body that fails the documented shape is 400.

    ``response`` is the JSON object returned when the body is accepted.
    """

    def __init__(self, response: Optional[dict] = None):
        self.response = response if response is not None else {"answers": []}
        self.bodies: list = []

    def __call__(self, endpoint, headers, raw_body):
        try:
            body = json.loads(raw_body.decode() or "null")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, "Bad Request", b'{"error": "body is not JSON"}'
        self.bodies.append(body)
        reason = decisions_shape_error(body)
        if reason:
            return 400, "Bad Request", json.dumps({"error": reason}).encode()
        return 200, "OK", json.dumps(self.response).encode()


def _pack_prompt(prompt: str) -> dict:
    try:
        parsed = json.loads(prompt) if isinstance(prompt, str) else None
    except json.JSONDecodeError:
        parsed = None
    if (not isinstance(parsed, dict) or "state" not in parsed
            or not isinstance(parsed.get("questions"), dict)
            or not parsed["questions"]):
        raise ValueError(
            "decisions prompt must be JSON with state and questions")
    return parsed


def _answer_block(parsed: dict) -> tuple[str, dict]:
    questions = parsed["questions"]
    block = questions.get("answer")
    if isinstance(block, dict):
        return "answer", block
    name, block = next(iter(questions.items()))
    if not isinstance(block, dict):
        raise ValueError("decisions question is not an object")
    return str(name), block


def _translate_question(name: str, block: dict) -> dict:
    raw_type = block.get("type")
    if raw_type in _PREDICATE_TYPES:
        out_type = "predicate"
    else:
        out_type = raw_type
    question: dict = {"name": name, "type": out_type}
    instructions = block.get("instructions")
    if isinstance(instructions, str):
        question["instructions"] = instructions
    if out_type == "choice" and isinstance(block.get("criteria"), dict):
        question["choices"] = [
            {
                "value": key if isinstance(key, str) else str(key),
                "description": val if isinstance(val, str) else str(val),
            }
            for key, val in block["criteria"].items()
        ]
    if out_type == "score" and isinstance(block.get("levels"), list):
        question["levels"] = block["levels"]
    return question


def _carries_image(node: Any) -> bool:
    """True when a pack value is an image part. Packs are text only."""
    if isinstance(node, dict):
        kind = node.get("type")
        if kind in {"input_image", "image", "image_url"}:
            return True
        if "image_url" in node or "input_image" in node:
            return True
        return any(_carries_image(value) for value in node.values())
    if isinstance(node, list):
        return any(_carries_image(value) for value in node)
    return False


def decisions_request(prompt: str) -> tuple[dict, dict]:
    """Pack prompt -> (original pack object, POST /v1/decisions body)."""
    parsed = _pack_prompt(prompt)
    if _carries_image(parsed.get("state")) or _carries_image(parsed.get("questions")):
        raise ValueError(
            "decisions input carries an image part; packs are text only")
    name, block = _answer_block(parsed)
    return parsed, {
        "model": _DECISIONS_MODEL,
        "input": json.dumps(parsed["state"]),
        "questions": [_translate_question(name, block)],
    }


def _decision_block(payload: dict) -> dict:
    answers = payload.get("answers")
    if not isinstance(answers, list) or not answers:
        raise ValueError("decisions response has no answers")
    named = next(
        (a for a in answers if isinstance(a, dict) and a.get("name") == "answer"),
        None)
    block = named if named is not None else next(
        (a for a in answers if isinstance(a, dict)), None)
    if not isinstance(block, dict):
        raise ValueError("decisions answer is not an object")
    return block


def _predicate_label(probability: float, question: Optional[dict],
                     threshold: Optional[float]) -> str:
    pos, neg = _noul_labels(question)
    cut = _NOUL_THRESHOLD if threshold is None else threshold
    return pos if probability >= cut else neg


class DecisionsBackend:
    """POST a typed pack item to OpenAI ``/v1/decisions``.

    The pack body is ``{state, questions: {answer: {type, instructions,
    criteria}}}``. This translates it. ``noul`` and yes-no become a
    predicate. Choice ``criteria`` become ``choices`` of ``{value,
    description}``. The model is ``gpt-6-luna``.

    ``KIND`` stays ``typed`` so a typed pack is not a kind mismatch. The
    registry kind that selects this class is ``decisions``.

    A predicate probability is P(true), mapped with the same 0.50 cut and
    the same template labels as the laya noul path. A refusal is not a
    label. When the response has no usage object, tokens are an estimate
    of the input and ``estimated`` is true.
    """

    KIND = "typed"

    def __init__(self, *, name: str, base_url: str, path: str,
                 auth: Optional[dict] = None, usage: Optional[dict] = None,
                 price: Optional[dict] = None, egress: str = "external",
                 noul_threshold: Optional[float] = None, transport=None):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.path = path
        self.auth = auth
        self.usage = usage or {}
        self.price = price
        self.egress = egress
        self.noul_threshold = noul_threshold
        self.transport = transport
        self.calls = 0

    def missing_creds(self) -> list[str]:
        if not self.auth:
            return []
        env = self.auth.get("env") or ""
        if not os.environ.get(env):
            return [f"{env} (provider {self.name})"]
        return []

    def secrets(self) -> list[tuple[str, str, str]]:
        if not self.auth:
            return []
        env = self.auth.get("env") or ""
        value = os.environ.get(env) or ""
        if not value:
            return []
        return [(value, env, self.auth.get("scheme") or "")]

    def generate(self, model_id: str, prompt: str, system: str = "") -> BackendResult:
        t0 = time.perf_counter()
        secrets = self.secrets()
        try:
            parsed, body = decisions_request(prompt)
            input_text = body["input"]
            endpoint = self.base_url + self.path
            headers = {"Content-Type": "application/json"}
            if self.auth:
                env = self.auth["env"]
                value = os.environ.get(env) or ""
                scheme = self.auth.get("scheme") or ""
                token = f"{scheme} {value}".strip() if scheme else value
                headers[self.auth["header"]] = token
            raw_body = encode_outbound_json(body, caller="bench.DecisionsBackend.generate")
            self.calls += 1
            if self.transport is not None:
                status, reason, raw = self.transport(endpoint, headers, raw_body)
            else:
                req = urllib.request.Request(
                    endpoint, data=raw_body, headers=headers, method="POST")
                try:
                    with _AUTH_HTTP_OPENER.open(req, timeout=60) as resp:
                        status, reason, raw = resp.status, resp.reason, resp.read()
                except urllib.error.HTTPError as exc:
                    status, reason, raw = exc.code, exc.reason, exc.read()
            if status < 200 or status >= 300:
                return BackendResult(
                    text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                    latency_s=round(time.perf_counter() - t0, 6),
                    estimated=False,
                    error=_redact(f"HTTP {status} {reason}", secrets))
            payload = json.loads(raw.decode() or "{}")
            if not isinstance(payload, dict):
                raise ValueError("decisions response is not an object")
            block = _decision_block(payload)
            question = _answer_block(parsed)[1]
            text, p_true = _render_decision(
                block, question, self.noul_threshold)
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
            in_path = self.usage.get("in") or "usage.input_tokens"
            out_path = self.usage.get("out") or "usage.output_tokens"
            tin = _dig(payload, in_path) if usage is not None else None
            tout = _dig(payload, out_path) if usage is not None else None
            if usage is not None and tin is not None:
                estimated = False
                tokens_in = int(tin)
                tokens_out = int(tout or 0)
            else:
                estimated = True
                tokens_in = estimate_tokens(input_text)
                tokens_out = 0
            text = _redact(text, secrets)
        except Exception as exc:
            return BackendResult(
                text="", tokens_in=0, tokens_thought=0, tokens_out=0,
                latency_s=round(time.perf_counter() - t0, 6),
                estimated=False, error=_redact(str(exc), secrets))
        return BackendResult(
            text=text,
            tokens_in=tokens_in,
            tokens_thought=0,
            tokens_out=tokens_out,
            latency_s=round(time.perf_counter() - t0, 6),
            estimated=estimated,
        )


def _refusal_reason(block: dict) -> str:
    for key in ("reason", "message", "explanation"):
        value = block.get(key)
        if isinstance(value, str) and value.strip():
            return value
    name = block.get("name")
    if isinstance(name, str) and name.strip():
        return name
    return "refusal"


def _render_decision(block: dict, question: dict,
                     threshold: Optional[float]) -> tuple[str, Optional[float]]:
    """Result text, and p_true when the answer was a predicate.

    A refusal has no ``answer`` key, so the runner scores it as a parse
    failure. The reason stays in the text. Choice keeps the probabilities
    beside a flat answer object the scorer can read.
    """
    if block.get("type") == "score":
        return json.dumps({"refusal": "unsupported answer type: score"}), None
    if block.get("type") == "refusal":
        return json.dumps({"refusal": _refusal_reason(block)}), None
    if block.get("type") == "predicate" or (
            block.get("type") is None and "probability" in block):
        p_true = float(block["probability"])
        label = _predicate_label(p_true, question, threshold)
        return json.dumps({"answer": label, "p_true": p_true}), p_true
    if block.get("type") == "choice" or (
            block.get("type") is None and "choice" in block):
        label = block.get("choice")
        if not isinstance(label, str) or not label:
            raise ValueError("decisions choice has no label")
        flat = json.dumps({"answer": label})
        extra = {}
        if "probabilities" in block:
            extra["probabilities"] = block["probabilities"]
        if "confidence" in block:
            extra["confidence"] = block["confidence"]
        if extra:
            return flat + "\n" + json.dumps(extra), None
        return flat, None
    raise ValueError("decisions answer is not a choice, predicate, or refusal")
