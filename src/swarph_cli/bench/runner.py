"""The N-way showdown loop -> the CONFUSION VIEW (spec §3), mirroring the
reference ``model_showdown.py``.

For each (model x task): dispatch to the model's backend, extract the answer,
score it. Output is deliberately NOT a bare scalar — a scalar reward-hacks
toward a degenerate always-one-answer strategy (a gun-shy always-SKIP model
topped a weighted-distance leaderboard while missing every real opportunity;
see ``2026-07-24-model-showdown-findings.md`` finding 2/methodological
conclusion 1). So :func:`run_pack` always returns the per-class breakdown
alongside the aggregate, and the CLI always PRINTS it.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from .backends import (
    DEEPSEEK_PEAK_SOURCE, Backend, BackendResult, BoundedAttempt, SubscriptionBackend, _redact,
)
from .prices import cost_usd, is_known, lookup
from .providers import egress_of_url
from .quality import score
from .signal_score import robust_report


@dataclass
class ModelSpec:
    id: str
    backend: str = "metered"
    label: str = ""
    provider: str = ""
    arm: Optional[object] = None

    def __post_init__(self):
        if not self.label:
            self.label = self.id


def parse_models(arg: str) -> list[ModelSpec]:
    """``--models`` csv -> specs. Each token is ``id[:backend[:label]]``;
    backend defaults to ``metered`` (spec §3/§4, decision #3 — bench does not
    auto-detect a provider-specific lane, the caller states it or takes the
    v1 default)."""
    specs = []
    for tok in arg.split(","):
        tok = tok.strip()
        if not tok:
            continue
        # rule:<module:callable> and typed-http:<url> carry colons in the
        # payload, so they cannot go through the id:backend:label split.
        if tok.startswith("provider:"):
            rest = tok[len("provider:"):]
            name, _, label = rest.partition(":")
            specs.append(ModelSpec(
                id=name, backend="provider", provider=name,
                label=label or f"provider:{name}"))
            continue
        # signal:<module:callable> is the deterministic signal-backtest arm
        # (#213). It carries colons in the payload, same as rule:.
        for prefix, backend in (
                ("typed-http:", "typed-http"), ("rule:", "rule"), ("signal:", "signal")):
            if tok.startswith(prefix):
                specs.append(ModelSpec(id=tok[len(prefix):], backend=backend, label=tok))
                break
        else:
            parts = tok.split(":")
            mid = parts[0]
            backend = parts[1] if len(parts) > 1 and parts[1] else "metered"
            label = parts[2] if len(parts) > 2 and parts[2] else mid
            specs.append(ModelSpec(id=mid, backend=backend, label=label))
    return specs


def class_of(task: dict) -> str:
    """The confusion-matrix bucket a task falls into. Prefers an explicit
    ``task.meta.class`` (as the reference judgment-pack builder emits:
    trap/edge/winner); falls back to the expected value for categorical tasks
    (the natural class label, e.g. BUY/SKIP) and to the task ``type``
    otherwise."""
    meta = task.get("meta") or {}
    if meta.get("class"):
        return str(meta["class"])
    if task.get("type") == "categorical":
        return str(task.get("expected"))
    return str(task.get("type"))


@dataclass
class TaskRow:
    task_id: str
    cls: str
    distance: float
    parse_ok: bool
    tokens_in: int
    tokens_thought: int
    tokens_out: int
    latency_s: float
    cost_usd: float
    estimated: bool
    error: Optional[str] = None
    not_run: Optional[str] = None
    text: str = ""


@dataclass
class ModelBoardRow:
    label: str
    model_id: str
    backend: str
    ran: int
    tasks_total: int
    mean_distance: float
    parse_fail: int
    total_tokens: int
    cost_usd: float
    mean_latency_s: Optional[float]
    estimated: bool
    per_class: dict = field(default_factory=dict)
    errors: int = 0
    partial: Optional[str] = None
    price_source: str = ""
    egress: str = ""
    base_url: str = ""
    path: str = ""
    kind: str = ""
    robust: Optional[dict] = None


def _dispatch(backend: Backend, model_id: str, prompt: str, system: str) -> BackendResult:
    return backend.generate(model_id, prompt, system)


def _bound(spec: ModelSpec, backends: dict[str, Backend]):
    if spec.arm is not None:
        return spec.arm
    # provider: is runnable only after the registry built an arm. The dict
    # entry is the selectable class, not a fallback host.
    if spec.backend == "provider":
        return None
    return backends.get(spec.backend)


_UNDECLARED = object()


def _arm_egress(spec: ModelSpec, backend) -> str:
    """Where this arm sends the prompt.

    Local only when ``egress`` is exactly ``"local"``. A declared
    ``"external"``, any other value, or no declaration is external. A
    typed-http spec with no ``egress`` attribute keeps its URL
    classification, so a loopback target stays local.
    """
    declared = getattr(backend, "egress", _UNDECLARED)
    if declared is _UNDECLARED:
        if spec.backend == "typed-http":
            return egress_of_url(spec.id)
        return "external"
    if declared == "local":
        return "local"
    return "external"


def _subscription_cli(spec: ModelSpec, backend) -> Optional[str]:
    """The CLI a subscription arm launches; each launch is counted, not priced (#2039)."""
    if not isinstance(backend, SubscriptionBackend):
        return None
    return {"codex": "codex", "subscription": "claude"}.get(spec.backend)


def windows_cli_shim(name: str, *, which=None) -> Optional[str]:
    """On win32, the path when `name` resolves only to a .cmd or .bat. Else None.

    A .exe and every non-Windows resolution return None, so wiring stays as it is.
    The .cmd path is never handed to CreateProcess or cmd.exe (#2044).
    """
    if not name or sys.platform != "win32":
        return None
    found = (which or shutil.which)(name)
    if not found:
        return None
    if os.path.splitext(found)[1].lower() in {".cmd", ".bat"}:
        return found
    return None


def _limit(value) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("dollar limits must be finite and non-negative") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("dollar limits must be finite and non-negative")
    return number


def _count_limit(value, name):
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError(f"{name} must be a positive integer")
    return value


class _Admission:
    def __init__(self, max_usd, max_usd_per_arm, max_tokens, max_calls, max_codex_calls,
                 max_claude_calls):
        self.max_usd = _limit(max_usd)
        self.max_usd_per_arm = _limit(max_usd_per_arm)
        self.max_tokens = _count_limit(max_tokens, "max_tokens")
        self.max_calls = _count_limit(max_calls, "max_calls")
        self.max_codex_calls = _count_limit(max_codex_calls, "max_codex_calls")
        if self.max_codex_calls is None:
            raise ValueError("a Codex call ceiling is required")
        # None is the default ceiling; an explicit one is a cap like --max-calls (#2039 #9156).
        self.claude_capped = max_claude_calls is not None
        self.max_claude_calls = _count_limit(max_claude_calls, "max_claude_calls") or 56
        self.hard = any(x is not None for x in (max_usd, max_usd_per_arm, max_tokens, max_calls))
        # A claude or codex launch has no proven $ or token bound, so those caps keep it out
        # (#2039, #2042). The default Codex ceiling and the auth_mode guard stay.
        self.spend_capped = any(x is not None for x in (max_usd, max_usd_per_arm, max_tokens))
        self.route_refusals: list[dict] = []
        self.usd = Decimal(0)
        self.arm_usd: dict[str, Decimal] = {}
        self.tokens = 0
        self.cli_calls = {"codex": 0, "claude": 0}
        self.unstarted = False
        self.entries: list[dict] = []

    def reserve(self, label, task_id, attempt: Optional[BoundedAttempt], cli: Optional[str]):
        # The runner is serial: this check + debit has no I/O, callback,
        # or suspension between it and the next attempt's use of the totals.
        if (self.max_calls is not None and len(self.entries) >= self.max_calls
                or cli and self.cli_calls[cli] >= self._cli_ceiling(cli)):
            return "call_cap", None
        tokens = attempt.input_limit + attempt.output_limit if attempt else 0
        usd = attempt.cost(attempt.input_limit, attempt.output_limit) if attempt else Decimal(0)
        arm_usd = self.arm_usd.get(label, Decimal(0))
        if ((self.max_usd is not None and self.usd + usd > self.max_usd)
                or (self.max_usd_per_arm is not None and arm_usd + usd > self.max_usd_per_arm)):
            return "spend_cap", None
        if self.max_tokens is not None and self.tokens + tokens > self.max_tokens:
            return "token_cap", None
        entry = {"arm": label, "task_id": task_id, "kind": "subscription" if cli else "metered",
                 "reserved_tokens": tokens if attempt else None, "reserved_usd": float(usd),
                 "accounted_tokens": tokens if attempt else None, "accounted_usd": float(usd),
                 "usage_verified": False}
        self.usd += usd
        self.arm_usd[label] = arm_usd + usd
        self.tokens += tokens
        if cli:
            self.cli_calls[cli] += 1
        self.entries.append(entry)
        return None, entry

    def release_unstarted(self, cli, entry):
        """A process that never started is not a launch (#2044)."""
        self.unstarted = True
        if cli and self.cli_calls.get(cli, 0):
            self.cli_calls[cli] -= 1
        if entry is not None and entry in self.entries:
            self.entries.remove(entry)

    def _cli_ceiling(self, cli):
        return self.max_codex_calls if cli == "codex" else self.max_claude_calls

    def reconcile(self, entry, attempt: BoundedAttempt, result: BackendResult) -> Optional[str]:
        if not result.usage_verified:
            return None  # Timeouts, 429s and unknown usage retain the entire reserve.
        generated = result.tokens_out + result.tokens_thought
        actual = attempt.cost(result.tokens_in, generated)
        reserved = attempt.cost(attempt.input_limit, attempt.output_limit)
        delta = actual - reserved
        self.usd += delta
        self.arm_usd[entry["arm"]] += delta
        self.tokens += result.total_tokens - (attempt.input_limit + attempt.output_limit)
        entry.update(usage_verified=True, accounted_tokens=result.total_tokens, accounted_usd=float(actual))
        if result.tokens_in > attempt.input_limit or generated > attempt.output_limit:
            return "provider_bound_violation"
        return None

    def report(self):
        return {"attempts": len(self.entries), "subscription_attempts": sum(self.cli_calls.values()),
                "subscription_attempts_by_cli": dict(self.cli_calls),
                "route_refusals": self.route_refusals,
                "accounted_usd": float(self.usd), "accounted_metered_tokens": self.tokens,
                "ledger": self.entries}


def preflight(specs: list[ModelSpec], backends: dict[str, Backend], *,
              pack: Optional[dict] = None, allow_egress: Optional[set[str]] = None,
              allow_unpriced: Optional[set[str]] = None,
              max_usd=None, max_usd_per_arm=None, max_tokens=None, max_calls=None,
              ) -> tuple[list[ModelSpec], list[str]]:
    """Credential preflight — BEFORE any dispatch, not discovered via a
    mid-run 401. Checks each spec's resolved backend's declared credential
    requirement (``Backend.missing_creds()``). -> ``(runnable_specs,
    warnings)``: specs with a missing/unwired backend are dropped and a
    clear, actionable warning is emitted naming exactly which model needs
    which credential."""
    # `allow_unpriced` is accepted for old callers but no longer grants an override.
    runnable: list[ModelSpec] = []
    warnings: list[str] = []
    allow_egress = allow_egress or set()
    hard = any(value is not None for value in (max_usd, max_usd_per_arm, max_tokens, max_calls))
    pack = pack or {}
    pack_kind = pack.get("request_kind")
    for spec in specs:
        backend = _bound(spec, backends)
        if backend is None:
            if spec.backend == "provider":
                warnings.append(
                    f"{spec.label}: provider {spec.provider or spec.id!r} is not in the registry — skipped")
            else:
                warnings.append(f"{spec.label} ({spec.backend}): no backend wired for {spec.backend!r} — skipped")
            continue
        cli_name = _subscription_cli(spec, backend)
        shim = windows_cli_shim(cli_name) if cli_name else None
        if shim:
            warnings.append(
                f"{spec.label}: {shim} is a Windows cmd shim, not a native executable; "
                f"put the native .exe on PATH")
            continue
        missing = backend.missing_creds() if hasattr(backend, "missing_creds") else []
        if missing:
            warnings.append(
                f"{spec.label} ({spec.backend}) requires {', '.join(missing)} (not set) — "
                f"skipped. export <the credential>=... to enable it, or pass --strict to "
                f"abort the whole run instead of skipping."
            )
            continue
        arm_kind = getattr(backend, "KIND", "semantic")
        if pack_kind and pack_kind != arm_kind:
            warnings.append(f"kind mismatch: pack={pack_kind} arm={arm_kind}")
            continue
        if pack.get("egress") == "on_box_only" and _arm_egress(spec, backend) != "local":
            who = spec.provider or spec.label
            if who not in allow_egress:
                warnings.append(
                    f"pack is on_box_only; arm {who} is external — "
                    f"pass --allow-egress {who} to override")
                continue
        supports = getattr(backend, "supports_bounded_attempt", None)
        cli_name = _subscription_cli(spec, backend)
        if cli_name in ("claude", "codex") and any(
                x is not None for x in (max_usd, max_usd_per_arm, max_tokens)):
            ceiling = "--max-claude-calls" if cli_name == "claude" else "--max-codex-calls"
            warnings.append(
                f"{spec.label}: a {cli_name} subscription arm runs only under launch-count "
                f"caps (--max-calls, {ceiling}); --max-usd, --max-usd-per-arm "
                f"and --max-tokens skip it")
            continue
        if hard and not (_subscription_cli(spec, backend) or (supports and supports(spec.id))):
            warnings.append(f"{spec.label}: backend has no proven single-attempt cost bound — skipped")
            continue
        runnable.append(spec)
    return runnable, warnings


def _call_cost(spec: ModelSpec, backend, result: BackendResult) -> tuple[float, str, bool]:
    price = getattr(backend, "price", None)
    if isinstance(price, dict) and "in_per_mtok" in price:
        usd = (result.tokens_in * float(price["in_per_mtok"])
               + result.tokens_out * float(price.get("out_per_mtok") or 0)) / 1_000_000
        return usd, str(price.get("source") or "registry"), False
    if is_known(spec.id):
        pin, pout = lookup(spec.id)
        usd = (result.tokens_in * pin + (result.tokens_thought + result.tokens_out) * pout) / 1_000_000
        return usd, "prices.py", False
    return 0.0, "unknown", True


def _secrets_of(specs, backends) -> list:
    found = []
    for spec in specs:
        backend = _bound(spec, backends)
        if backend is not None and hasattr(backend, "secrets"):
            found.extend(backend.secrets())
    return found


def _taskrow_from_ledger(item: dict) -> TaskRow:
    return TaskRow(
        task_id=item["task_id"],
        cls=item.get("cls") or "",
        distance=float(item.get("distance") or 0.0),
        parse_ok=bool(item.get("parse_ok")),
        tokens_in=int(item.get("tokens_in") or 0),
        tokens_thought=int(item.get("tokens_thought") or 0),
        tokens_out=int(item.get("tokens_out") or 0),
        latency_s=float(item.get("latency_s") or 0.0),
        cost_usd=float(item.get("cost_usd") or 0.0),
        estimated=bool(item.get("estimated")),
        error=item.get("error"),
        not_run=item.get("not_run"),
        text=item.get("text") or "",
    )


def _skipped(task: dict, reason: str) -> TaskRow:
    """A task that was not scored. rate_limit is retryable, never an ABSTAIN."""
    return TaskRow(
        task_id=task["id"], cls=class_of(task), distance=0.0, parse_ok=False,
        tokens_in=0, tokens_thought=0, tokens_out=0, latency_s=0.0,
        cost_usd=0.0, estimated=False, error=reason, not_run=reason, text="",
    )


def run_pack(
    specs: list[ModelSpec],
    pack: dict,
    backends: dict[str, Backend],
    *,
    task_ids: Optional[list[str]] = None,
    max_usd: Optional[float] = None,
    max_usd_per_arm: Optional[float] = None,
    max_tokens: Optional[int] = None,
    max_calls: Optional[int] = None,
    max_codex_calls: int = 56,
    max_claude_calls: Optional[int] = None,
    allow_egress: Optional[set[str]] = None,
    ledger_path: Optional[str] = None,
    sleeper=None,
) -> dict:
    """Run every spec against every task in ``pack`` (or a ``task_ids``
    subset). ``backends`` maps backend-name ("metered"/"subscription"/...) ->
    a :class:`~swarph_cli.bench.backends.Backend` instance — the injectable
    seam that keeps every test offline (fake backends are passed in here,
    never constructed inside this function).

    Returns ``{"theme", "tasks_total", "board": [...ranked...], "detail":
    {label: [TaskRow, ...]}}``. ``board`` is ranked by ``(mean_distance,
    cost_usd)`` but EVERY row carries ``per_class`` — the confusion view is
    always present, never optional. The optional `transport_error` flag
    means native HTTP I/O failed, not that the provider sent an invalid reply.
    """
    tasks = pack.get("tasks", [])
    if task_ids is not None:
        wanted = set(task_ids)
        tasks = [t for t in tasks if t.get("id") in wanted]
    system = pack.get("system") or ""

    board: list[ModelBoardRow] = []
    detail: dict[str, list[TaskRow]] = {}
    admission = _Admission(max_usd, max_usd_per_arm, max_tokens, max_calls, max_codex_calls,
                           max_claude_calls)
    if admission.hard and len({s.label for s in specs}) != len(specs):
        raise ValueError("hard limits require distinct arm labels")
    partial = None
    secrets = _secrets_of(specs, backends)
    allow_egress = allow_egress or set()
    overrides = []
    sleep = sleeper or time.sleep
    run_aborted = False
    transport_error = False
    prior_detail: dict = {}
    if ledger_path:
        ledger = Path(ledger_path)
        if admission.hard:
            # A new run needs a fresh budget; don't silently reset it mid-ledger
            # or let two runners both claim the same cap after an interruption.
            os.close(os.open(ledger, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        elif ledger.is_file():
            try:
                prior_detail = json.loads(ledger.read_text(encoding="utf-8")).get("detail") or {}
            except (OSError, json.JSONDecodeError):
                prior_detail = {}

    for spec in specs:
        backend = _bound(spec, backends)
        if backend is None:
            raise KeyError(f"no backend wired for {spec.backend!r} (model {spec.id!r})")
        who = spec.provider or spec.label
        if who in allow_egress:
            overrides.append({
                "provider": who,
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })

        resumed = {}
        for item in prior_detail.get(spec.label) or []:
            if isinstance(item, dict) and item.get("task_id") and item.get("error") is None and not item.get("not_run"):
                resumed[item["task_id"]] = _taskrow_from_ledger(item)

        rows: list[TaskRow] = []
        signal_obs: list[dict] = []
        arm_stopped = None
        cli = _subscription_cli(spec, backend)
        codex = cli == "codex"
        price = getattr(backend, "price", None)
        price_source = price.get("source", "") if isinstance(price, dict) else ""
        if cli in ("claude", "codex") and admission.spend_capped:
            partial = arm_stopped = "launch_cap_only"
        elif cli == "claude" and (admission.hard or admission.claude_capped) and tasks and not run_aborted:
            check = getattr(backend, "route_check", None)
            try:
                refused = check() if check else "unverified_route"
            except Exception:
                refused = "unknown"
            if refused:
                admission.route_refusals.append({"arm": spec.label, "refusal": refused})
                partial = arm_stopped = "route_refused"
        for task in tasks:
            if task["id"] in resumed:
                rows.append(resumed[task["id"]])
                continue
            if run_aborted:
                rows.append(_skipped(task, "aborted"))
                continue
            if arm_stopped:
                rows.append(_skipped(task, arm_stopped))
                continue
            prepare = getattr(backend, "bounded_attempt", None)
            attempt = prepare(spec.id, task["prompt"], system) if prepare else None
            if attempt:
                price_source = getattr(attempt, "source", "") or DEEPSEEK_PEAK_SOURCE
            if admission.hard and not (attempt or cli):
                partial = arm_stopped = "uncapped_backend"
                rows.append(_skipped(task, arm_stopped))
                continue
            refusal = None
            receipt = None
            for retry in range(1 if cli else 3):
                if attempt or cli:
                    refusal, receipt = admission.reserve(spec.label, task["id"], attempt, cli)
                    if refusal:
                        break
                if retry:
                    sleep(60 if retry == 1 else 300)
                result = (attempt.send() if attempt else _dispatch(
                    backend, spec.id, task["prompt"], system))
                transport_error |= result.transport_error
                if receipt:
                    receipt["status"] = ("rate_limit" if result.error == "rate_limit"
                                         else "error" if result.error else "ok")
                if cli and getattr(result, "never_started", False):
                    admission.release_unstarted(cli, receipt)
                    refusal = arm_stopped = "never started"
                    break
                if attempt:
                    refusal = admission.reconcile(receipt, attempt, result)
                    if refusal:
                        run_aborted = True
                        break
                if result.error != "rate_limit":
                    break
            if refusal:
                partial = refusal
                rows.append(_skipped(task, refusal))
                continue
            if result.error:
                result.error = _redact(result.error, secrets)
            if result.error and str(result.error).startswith("billing:"):
                # A billing leak aborts every remaining task on every arm.
                # The answer is already empty. One such call stops the run.
                partial = "aborted"
                run_aborted = True
                rows.append(TaskRow(
                    task_id=task["id"], cls=class_of(task), distance=0.0, parse_ok=False,
                    tokens_in=result.tokens_in, tokens_thought=result.tokens_thought,
                    tokens_out=result.tokens_out, latency_s=result.latency_s,
                    cost_usd=0.0, estimated=result.estimated, error=result.error,
                    not_run="aborted", text="",
                ))
                continue
            if result.error == "rate_limit":
                partial = "rate_limit"
                arm_stopped = "rate_limit"
                rows.append(_skipped(task, "rate_limit"))
                continue
            if result.error and getattr(result, "stop_arm", False):
                partial = arm_stopped = "provider_refused"
            if result.error:
                rows.append(TaskRow(
                    task_id=task["id"], cls=class_of(task), distance=1.0, parse_ok=False,
                    tokens_in=0, tokens_thought=0, tokens_out=0, latency_s=result.latency_s,
                    cost_usd=0.0, estimated=result.estimated, error=result.error,
                ))
                continue
            sc = score(task, result.text)
            if codex:
                usd, unknown = 0.0, False
            elif attempt:
                usd = receipt["accounted_usd"] if result.usage_verified else 0.0
                unknown = not result.usage_verified
            else:
                usd, _source, unknown = _call_cost(spec, backend, result)
                if unknown:
                    usd = cost_usd(spec.id, result.tokens_in, result.tokens_thought, result.tokens_out)
            rows.append(TaskRow(
                task_id=task["id"], cls=class_of(task), distance=sc["distance"],
                parse_ok=sc["parse_ok"], tokens_in=result.tokens_in,
                tokens_thought=result.tokens_thought, tokens_out=result.tokens_out,
                latency_s=result.latency_s,
                cost_usd=usd,
                estimated=result.estimated or unknown,
                text=result.text,
            ))
            if spec.backend == "signal":
                meta = task.get("meta") or {}
                fwd = meta.get("fwd")
                predicted = sc.get("parsed")
                signal_obs.append({
                    "cls": class_of(task),
                    "date": str(meta.get("date") or ""),
                    "fwd": float(fwd) if isinstance(fwd, (int, float)) and not isinstance(fwd, bool) else None,
                    "expected": str(task.get("expected") or ""),
                    "predicted": str(predicted).strip().upper() if predicted is not None else "",
                })
        detail[spec.label] = rows

        done = [r for r in rows if r.error is None and not r.not_run]
        weights = {t["id"]: t.get("weight", 1.0) for t in tasks}
        w_sum = sum(weights.get(r.task_id, 1.0) for r in done) or 1.0
        mean_distance = round(sum(r.distance * weights.get(r.task_id, 1.0) for r in done) / w_sum, 4) \
            if done else 1.0

        per_class: dict[str, dict] = {}
        for r in done:
            c = per_class.setdefault(r.cls, {"n": 0, "hits": 0, "sum_distance": 0.0})
            c["n"] += 1
            c["sum_distance"] += r.distance
            if r.distance <= 0.0:
                c["hits"] += 1
        for c in per_class.values():
            c["hit_rate"] = round(c["hits"] / c["n"], 4) if c["n"] else 0.0
            c["mean_distance"] = round(c["sum_distance"] / c["n"], 4) if c["n"] else 1.0
            del c["sum_distance"]

        board.append(ModelBoardRow(
            label=spec.label, model_id=spec.id, backend=spec.backend,
            ran=len(done), tasks_total=len(tasks),
            mean_distance=mean_distance,
            parse_fail=sum(1 for r in done if not r.parse_ok),
            total_tokens=sum(r.tokens_in + r.tokens_thought + r.tokens_out for r in done),
            cost_usd=round(sum(r.cost_usd for r in done), 8),
            mean_latency_s=round(sum(r.latency_s for r in done) / len(done), 2) if done else None,
            estimated=any(r.estimated for r in done),
            per_class=per_class,
            errors=sum(1 for r in rows if r.error and not r.not_run),
            partial=next((r.not_run for r in rows if r.not_run), None),
            price_source=price_source,
            egress=_arm_egress(spec, backend),
            base_url=getattr(backend, "base_url", ""),
            path=getattr(backend, "path", ""),
            kind=getattr(backend, "KIND", ""),
            robust=robust_report(signal_obs) if spec.backend == "signal" else None,
        ))

    board.sort(key=lambda b: (b.mean_distance, b.cost_usd))
    payload = {
        "theme": pack.get("theme"),
        "tasks_total": len(tasks),
        "partial": partial,
        "aborted": run_aborted,
        "exit_code": 1 if partial else 0,
        "egress_overrides": overrides,
        "board": [
            {k: v for k, v in vars(b).items() if k != "robust" or v is not None}
            for b in board
        ],
        "detail": {label: [vars(r) for r in rows] for label, rows in detail.items()},
    }
    if transport_error:
        payload["transport_error"] = True
    if admission.hard or admission.entries or admission.route_refusals or admission.unstarted:
        payload["admission"] = admission.report()
        clis = {_subscription_cli(spec, _bound(spec, backends)) for spec in specs}
        notes = [f"{name}: subscription, not metered, no token ceiling; "
                 f"at most {ceiling} CLI launches across arms, 300s per launch."
                 for cli, name, ceiling in (("codex", "Codex", max_codex_calls),
                                            ("claude", "Claude", admission.max_claude_calls)) if cli in clis]
        if notes:
            payload["admission"]["subscription_note"] = " ".join(notes)
    text = _redact(json.dumps(payload), secrets)
    if ledger_path:
        Path(ledger_path).write_text(text, encoding="utf-8")
    return json.loads(text)
