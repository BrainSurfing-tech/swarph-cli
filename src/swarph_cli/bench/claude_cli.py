"""claude -p transport for the bench `subscription` backend (#999). Subscription-only,
isolated, billing-guarded. Measured 2026-09-29: without the isolation flags one call loaded
286 tools and 213k cache-write tokens; with them, 0 tools and ~421 input tokens."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Optional

# Every ANTHROPIC_* and CLAUDE_CODE_USE_* name: keys, tokens, base URLs and provider switches.
# Measured 2026-12-13 on 2.1.332: `auth status` reports ANTHROPIC_BASE_URL and
# CLAUDE_CODE_USE_GATEWAY as a claude.ai login, so the pre-launch check cannot see them.
_STRIP_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "SWARPH_CHANNEL")
_STATUS_ARGV = ["claude", "auth", "status", "--json"]
_LABEL = re.compile(r"[A-Za-z_.]{1,32}")
# Plans seen on a working subscription launch; any other value is refused until observed.
_PLANS = frozenset({"max"})
# Managed settings apply whatever --setting-sources says, and can route the CLI through a
# gateway or custom endpoint that `auth status` does not report (plan-review #9148). Only keys
# seen to carry no routing are allowed (lab-ovh /etc/claude-code, 2026-12-13); any other refuses.
_MANAGED_DIRS = {"linux": "/etc/claude-code", "darwin": "/Library/Application Support/ClaudeCode",
                 "win32": r"C:\Program Files\ClaudeCode"}
_MANAGED_SAFE_KEYS = frozenset({"channelsEnabled", "allowedChannelPlugins"})
_RATE = ("usage limit", "rate limit", "429", "overloaded")


@dataclass
class CliResult:
    text: str
    tokens_in: int
    tokens_out: int
    api_key_source: Optional[str]
    cost_equiv: Optional[float]
    error: Optional[str] = None
    never_started: bool = False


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


def _is_wsl() -> bool:
    """True on WSL, and when /proc/version cannot be read: unreadable evidence is not native."""
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8").lower()
    except OSError:
        return True


def _managed_root() -> Optional[Path]:
    # WSL can also apply a Windows file policy (plan-review #9150), which is not verified here.
    if sys.platform == "linux" and _is_wsl():
        return None
    root = _MANAGED_DIRS.get(sys.platform)
    return Path(root) if root else None


def managed_settings_refusal(root: Optional[Path]) -> Optional[str]:
    """None when the file-based managed settings set only keys known to carry no routing.
    Absence is a pass; any other read or listing error refuses. MDM profiles and
    server-managed settings are not files here and are not checked."""
    if root is None:
        return "managed_settings_unverified_platform"
    drop_in = root / "managed-settings.d"
    try:
        names = sorted(os.listdir(drop_in))
    except FileNotFoundError:
        names = []
    except OSError:
        return "managed_settings"
    for f in [root / "managed-settings.json", *(drop_in / n for n in names if n.endswith(".json"))]:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return "managed_settings"
        if not isinstance(data, dict) or set(data) - _MANAGED_SAFE_KEYS:
            return "managed_settings"
    return None


def subscription_route(env: dict, *, status_runner=subprocess.run, timeout: int = 30) -> Optional[str]:
    """None only when `claude auth status` reports a stored claude.ai subscription login on the
    first-party API (#2039 plan-review #9140). Anything else,
    including a timeout or non-JSON, is the refusal label. The label is the method and provider
    names only: the status JSON also carries the account's email and org id."""
    try:
        p = status_runner(_STATUS_ARGV, capture_output=True, text=True, env=env, timeout=timeout)
        d = json.loads(p.stdout or "")
    except Exception:
        return "unknown"
    if getattr(p, "returncode", None) != 0 or not isinstance(d, dict):
        return "unknown"
    if (d.get("loggedIn") is True and d.get("authMethod") == "claude.ai"
            and d.get("apiProvider") == "firstParty"
            and isinstance(d.get("subscriptionType"), str) and d["subscriptionType"] in _PLANS):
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


def route_refusal(*, status_runner=subprocess.run) -> Optional[str]:
    """The bench's check before a capped claude arm's first launch (#2039): None, or the refusal
    label. It reads the file-based managed settings and the CLI's own login report, so it does
    not prove the effective routing; registry, MDM and server-managed policy are not checked."""
    return managed_settings_refusal(_managed_root()) or subscription_route(
        clean_env(dict(os.environ)), status_runner=status_runner)


def call(model_id: str, prompt: str, system: str, *, runner=None, spawn=None,
         timeout: int = 300) -> CliResult:
    argv = build_argv(model_id, system)
    env = clean_env(dict(os.environ))
    # A supplied runner is a completed-run double. It cannot prove the child
    # never existed, so an error from it stays a normal result.
    if runner is not None:
        p = runner(argv, input=prompt, capture_output=True, text=True, env=env, timeout=timeout)
        return parse_stream((p.stdout or "").splitlines())
    try:
        proc = (spawn or subprocess.Popen)(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, text=True)
    except OSError as exc:
        return CliResult("", 0, 0, None, None, error=str(exc), never_started=True)
    # The child exists. An error from communicate kills and reaps it
    # inside this context, then propagates as a counted launch.
    with proc:
        try:
            stdout, _stderr = proc.communicate(input=prompt, timeout=timeout)
        except BaseException:
            proc.kill()
            try:
                if sys.platform == "win32":
                    proc.communicate()
                else:
                    proc.wait()
            except Exception:
                pass
            raise
    return parse_stream((stdout or "").splitlines())
