"""claude -p transport for the bench `subscription` backend (#999). Subscription-only,
isolated, billing-guarded. Measured 2026-09-29: without the isolation flags one call loaded
286 tools and 213k cache-write tokens; with them, 0 tools and ~421 input tokens."""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from typing import Optional

# Every ANTHROPIC_* and CLAUDE_CODE_USE_* name: keys, tokens, base URLs and provider switches.
# Measured 2026-12-13 on 2.1.332: `auth status` reports ANTHROPIC_BASE_URL and
# CLAUDE_CODE_USE_GATEWAY as a claude.ai login, so the pre-launch check cannot see them.
_STRIP_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "SWARPH_CHANNEL")
_STATUS_ARGV = ["claude", "auth", "status", "--json"]
_LABEL = re.compile(r"[A-Za-z_.]{1,32}")
_RATE = ("usage limit", "rate limit", "429", "overloaded")


@dataclass
class CliResult:
    text: str
    tokens_in: int
    tokens_out: int
    api_key_source: Optional[str]
    cost_equiv: Optional[float]
    error: Optional[str] = None


def build_argv(model_id: str, system: str) -> list:
    # Card #1090: one token each. --mcp-config is variadic, so a following
    # JSON token is consumed only while the token after that is a flag.
    return ["claude", "-p", "--model", model_id, "--system-prompt", system, "--max-turns", "1",
            "--output-format", "stream-json", "--verbose",
            "--tools=", "--strict-mcp-config",
            '--mcp-config={"mcpServers":{}}', "--setting-sources="]


def clean_env(env: dict) -> dict:
    """Drop every ANTHROPIC_*, CLAUDE_CODE_USE_* and SWARPH_CHANNEL* name, including ones not listed yet."""
    return {k: v for k, v in env.items() if not k.startswith(_STRIP_PREFIXES)}


def subscription_route(env: dict, *, status_runner=subprocess.run, timeout: int = 30) -> Optional[str]:
    """None only when `claude auth status` reports a stored claude.ai subscription login on the
    first-party API, checked BEFORE the model launch (#2039 plan-review #9140). Anything else,
    including a timeout or non-JSON, is the refusal label. The label is the method and provider
    names only: the status JSON also carries the account's email and org id."""
    try:
        p = status_runner(_STATUS_ARGV, capture_output=True, text=True, env=env, timeout=timeout)
        d = json.loads(p.stdout or "")
    except Exception:
        return "unknown"
    if not isinstance(d, dict):
        return "unknown"
    if (d.get("loggedIn") is True and d.get("authMethod") == "claude.ai"
            and d.get("apiProvider") == "firstParty" and d.get("subscriptionType")):
        return None
    parts = [str(d.get(k)) for k in ("authMethod", "apiProvider")]
    return "/".join(parts) if all(_LABEL.fullmatch(x) for x in parts) else "unknown"


def parse_stream(lines) -> CliResult:
    key, res = None, None
    for ln in lines:
        try:
            e = json.loads(ln)
        except Exception:
            continue
        if e.get("type") == "system" and e.get("subtype") == "init":
            key = e.get("apiKeySource")
        elif e.get("type") == "result":
            res = e
    # A known non-none source is billing evidence even when the stream ends without a result
    # (#2039 validate #9139): checking for the result first let a capped run keep launching.
    if res is None and key in (None, "none"):
        return CliResult("", 0, 0, key, None, error="no_result")
    res = res or {}
    u = res.get("usage") or {}
    tin = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    out = CliResult(res.get("result") or "", tin, int(u.get("output_tokens") or 0), key, res.get("total_cost_usd"))
    if key != "none":
        return CliResult("", tin, out.tokens_out, key, out.cost_equiv, error=f"billing:{key}")
    if res.get("is_error"):
        msg = (res.get("result") or "").lower()
        out.text = ""
        out.error = "rate_limit" if any(t in msg for t in _RATE) else f"cli_error:{res.get('subtype')}"
    return out


def call(model_id: str, prompt: str, system: str, *, runner=subprocess.run,
         status_runner=subprocess.run, timeout: int = 300) -> CliResult:
    import os
    env = clean_env(dict(os.environ))
    refused = subscription_route(env, status_runner=status_runner)
    if refused:
        return CliResult("", 0, 0, None, None, error=f"billing:{refused}")
    p = runner(build_argv(model_id, system), input=prompt, capture_output=True, text=True,
               env=env, timeout=timeout)
    return parse_stream((p.stdout or "").splitlines())
