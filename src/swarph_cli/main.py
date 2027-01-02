"""``swarph`` entry-point — Phase 2 one-shot + Phase 2.5 import.

v0.0.1 was the scaffold (banner-only). v0.1.0 shipped the Phase 2
one-shot falsifiability gate. v0.2.0 adds the Phase 2.5 ``import``
verb per PLAN.md §17.6 forward-reorder.

Verb dispatch shape: if the first arg matches a known verb keyword
(currently ``import``), the rest of argv is passed to that verb's
handler. Otherwise argv is treated as the one-shot path (positional
prompt + flags). Phase 3+ adds ``--ask``, ``list-peers``,
``list-adapters``; Phase 5 adds ``chat`` REPL; Phase 5.5 adds
``onboard``/``ratify``; Phase 5.7 adds ``daemon``.

Disambiguation note: a literal one-shot prompt that starts with the
word "import" (e.g. ``swarph "import this report"``) collides with
the verb. Workaround: rephrase (``swarph "please import this
report"``) — the collision is rare and the verb takes precedence.
"""

from __future__ import annotations

import argparse
from . import _credential_args
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

from swarph_cli import __version__
from swarph_cli.caller import default_caller
from swarph_cli.console_safe import configure_stdio, print_safe
from swarph_cli.gateway_default import GatewayNotConfigured
import swarph_cli.proc_limit as proc_limit


_BANNER = """\
      ╭───╮
      │ ◉ │
   ╭──┴───┴──╮
   │  swarph │  v{version}
   ╰──┬───┬──╯       spawn │ chat │ daemon
      │ ◉ │
      ╰───╯

Usage:
  swarph "your prompt here" [--provider gemini] [--model gemini-2.5-flash]
  swarph chat [--provider deepseek] [--model deepseek-v4-flash] [--system PROMPT]
  swarph spawn <role-or-path> [--onboarding PATH] [--dry-run]
  swarph import <path-to-source-session> [--report-only] [--target-session NAME]
  swarph onboard <peer-name> [--gateway URL]
  swarph ratify <peer-name> [--reason "<text>"] [--witness-name <self>]
  swarph daemon [--state-dir DIR] [--self NAME] [--poll-seconds N]
  swarph mesh send <peer> --kind question (--content "..." | --content-file PATH | --content -)

Examples:
  swarph "explain Hawkes process briefly"
  swarph "list 5 tickers" --json
  swarph chat --provider claude
  swarph spawn lab                                   # ~/.config/swarph/cells/lab.yaml
  swarph spawn ./cell.yaml --dry-run
  swarph import ~/.claude/projects/.../X.jsonl --report-only
  swarph onboard new-peer-name
  swarph ratify new-peer-name --reason "handshake covers four invariants"

Status: Phase 2 one-shot + Phase 2.5 import + Phase 5 REPL +
Phase 5.5 onboard/ratify + Phase 5.6 daemon + Phase 7 spawn ready.
Layer-2 mesh bridge ships as `swarph mesh`; REPL /inbox /reply
slash commands (Phase 5.6b) ship in subsequent releases.

Docs: https://github.com/BrainSurfing-tech/swarph-cli/blob/main/docs/architecture-overview.md
"""

# Known verb keywords that route to their own handler. Order matters
# only for disambiguation against one-shot prompts (rare).
_VERB_HANDLERS: dict[str, str] = {
    # verb keyword: dotted-path to handler function (lazy-imported)
    "init": "swarph_cli.commands.init.run_init",
    "add": "swarph_cli.commands.add.run_add",
    "scan": "swarph_cli.commands.security.run_scan",
    "import": "swarph_cli.commands.import_session.run_import",
    "chat": "swarph_cli.commands.chat.run_chat",
    "onboard": "swarph_cli.commands.onboard.run_onboard",
    "join": "swarph_cli.commands.join.run_join",
    "version": "swarph_cli.commands.version.run_version",
    "ratify": "swarph_cli.commands.ratify.run_ratify",
    "daemon": "swarph_cli.commands.daemon.run_daemon",
    "codex-waker": "swarph_cli.commands.codex_waker.run_codex_waker",
    "spawn": "swarph_cli.commands.spawn.run_spawn",
    "install-hook": "swarph_cli.commands.install_hook.run_install_hook",
    "install-codex-hooks": "swarph_cli.commands.install_codex_hooks.run_install_codex_hooks",
    "hook-output": "swarph_cli.commands.hook_output.run_hook_output",
    "codex-hook-output": "swarph_cli.commands.codex_hook_output.run_codex_hook_output",
    "install-wake-hook": "swarph_cli.commands.install_wake_hook.run_install_wake_hook",
    "wake-hook-output": "swarph_cli.commands.wake_hook_output.run_wake_hook_output",
    "postcompact-hook-output": "swarph_cli.commands.postcompact_hook_output.run_postcompact_hook_output",
    "rowclear-hook": "swarph_cli.commands.rowclear_hook.run_rowclear_hook",
    "install-postcompact-hook": "swarph_cli.commands.install_postcompact_hook.run_install_postcompact_hook",
    "install-opencode-plugin": "swarph_cli.commands.install_opencode_plugin.run_install_opencode_plugin",
    "memory-emit-hook": "swarph_cli.commands.memory_emit_hook.run_memory_emit_hook",
    "codegraph-hook": "swarph_cli.commands.codegraph_hook.run_codegraph_hook",
    "watchdog": "swarph_cli.commands.watchdog.run_watchdog",
    "hooks": "swarph_cli.commands.hooks.run_hooks",
    "gh-route": "swarph_cli.commands.gh_route.run_gh_route",
    "secret-guard": "swarph_cli.commands.secret_guard.run_secret_guard",
    # card #470: clean one file before it is shared.
    "redact": "swarph_cli.commands.redact_file.run_redact",
    "protocol-handler": "swarph_cli.commands.protocol_handler.run_protocol_handler",
    "memory-sync": "swarph_cli.commands.memory_sync.run_memory_sync",
    "memory": "swarph_cli.commands.memory.run_memory",
    "timeline": "swarph_cli.commands.timeline.run_timeline",
    "mesh": "swarph_cli.commands.mesh.run_mesh",
    "peer-reply-drain": "swarph_cli.commands.peer_reply_drain.run_peer_reply_drain",
    "monitor": "swarph_cli.commands.monitor.run_monitor",
    "doctor": "swarph_cli.commands.monitor.run_doctor",
    "proxy": "swarph_cli.commands.proxy.run_proxy",
    "board": "swarph_cli.commands.board.run_board",
    # card #1405: research pipeline on subscription lanes (library: swarph_mesh.skunkworks).
    "skunkworks": "swarph_cli.commands.skunkworks.run_skunkworks",
    # card #1297: propose a decision or an action. The commander decides.
    "commander": "swarph_cli.commands.commander.run_commander",
    "group": "swarph_cli.commands.group.run_group",
    "rights": "swarph_cli.commands.group.run_rights",
    "roster": "swarph_cli.commands.roster.run_roster",
    "sweep": "swarph_cli.commands.sweep.run_sweep_cmd",
    "triage": "swarph_cli.commands.triage.run_triage_cmd",
    # card #1445 phase 1b: usage pools table + Codex rollout reader.
    "usage": "swarph_cli.commands.usage.run_usage",
    "mcp-server": "swarph_cli.commands.mcp_server.run_mcp_server",
    "compress": "swarph_cli.commands.compress.run_compress",
    "committee": "swarph_cli.commands.committee.run_committee",
    "cell": "swarph_cli.commands.cell.run_cell",
    "brain-ask": "swarph_cli.commands.brain_ask.run_brain_ask",
    "brain": "swarph_cli.commands.brain.run_brain",
    # #684 / #656 v1.1: between-sessions memory pass — verb only; never a default.
    "dreaming": "swarph_cli.commands.dreaming.run_dreaming",
    "gateway": "swarph_cli.commands.gateway.run_gateway",
    "service": "swarph_cli.commands.service.run_service",
    "channel": "swarph_cli.commands.channel.run_channel",
    "channel-serve": "swarph_cli.commands.channel.run_channel_serve",
    "env": "swarph_cli.commands.env.run_env",
    "event": "swarph_cli.commands.event.run_event",
    "schedule": "swarph_cli.commands.schedule.run_schedule",
    "subscribe": "swarph_cli.commands.subscribe.run_subscribe",
    "lane": "swarph_cli.commands.lane.run_lane",
    "install-multiplexer": "swarph_cli.commands.install_multiplexer.run_install_multiplexer",
    "highlight": "swarph_cli.commands.highlight.run_highlight",
    "codegraph": "swarph_cli.commands.codegraph.run_codegraph",
    "bench": "swarph_cli.commands.bench.run_bench",
    # #523: reads a file bundled in this package. NO network, no gateway,
    # no token -- the audience is cells that have not set up yet.
    "guide": "swarph_cli.commands.guide.run_guide",
    # Future: "list-peers", "list-adapters", etc.
}


def registered_verbs() -> list[str]:
    """#547: THE registry, enumerated. The no-args banner and `swarph guide` derive
    from this one source; tests/test_547 asserts banner == guide == registry as SETS,
    so a verb added here without a guide entry is a red test, not a silent gap."""
    return sorted(_VERB_HANDLERS)


def _verbs_block(width: int = 78) -> str:
    """#547: the banner lists what EXISTS. Before this it listed 8 of 52 verbs by hand
    and a reader experienced a small tool, not a gap."""
    import textwrap
    verbs = registered_verbs()
    head = f"Verbs ({len(verbs)}) -- each has --help and a guide entry (swarph guide <verb>):"
    # break_on_hyphens would split a verb at a wrap (wake-hook-output
    # became "wake-hook-" / "output" once the list grew past the width).
    return head + "\n" + textwrap.fill(
        ", ".join(verbs), width=width,
        initial_indent="  ", subsequent_indent="  ",
        break_on_hyphens=False, break_long_words=False,
    ) + "\n"


def _build_parser(parser_type=argparse.ArgumentParser) -> argparse.ArgumentParser:
    p = parser_type(
        prog="swarph",
        description=(
            "swarph — the mesh CLI: spawn and run agent cells, talk to the mesh, "
            "and query the brain. Also a one-shot multi-LLM prompt tool."
        ),
        epilog=(
            "verbs: " + ", ".join(sorted(_VERB_HANDLERS)) + "\n\n"
            "getting started:\n"
            # #319: name the command that WORKS non-interactively — bare
            # `swarph init <name>` prompts for --provider on a TTY but REFUSES
            # in a script/CI pipe, and the doc must not disagree with the
            # requirement where the disagreement is invisible to its author.
            "  swarph init <name> --provider <provider>\n"
            "                             scaffold your own cell (no gateway needed)\n"
            "  swarph spawn <name>       run it\n"
            "  swarph gateway serve      run your own mesh-gateway "
            "(needs: pip install 'swarph-cli[gateway]')\n"
            "  swarph onboard <peer>     join an EXISTING mesh (needs its URL + a token)\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "prompt",
        nargs="?",
        default=None,
        help='Prompt to send (one-shot mode). Omit to print a usage banner.',
    )
    p.add_argument(
        "--provider",
        default="gemini",
        help="LLM provider for the one-shot path (default: gemini). "
        "For agent CELLS see `swarph init --provider`, which lists the "
        "spawn providers actually supported.",
    )
    p.add_argument(
        "--model",
        default=None,
        help="Provider-specific model id. Defaults to the adapter's default_model.",
    )
    p.add_argument(
        "--caller",
        default=None,
        help='Caller-convention slug (dotted lowercase). Defaults to '
        '"cli.oneshot.<user>" for the current OS user.',
    )
    p.add_argument(
        "--system",
        default=None,
        help="System prompt prepended to the conversation.",
    )
    p.add_argument(
        "--temperature",
        type=float,
        default=0.7,
        help="Sampling temperature (default 0.7).",
    )
    p.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="Max output tokens (provider default if omitted).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Parse response as JSON (TRIGGER for the swarph-mesh JSON "
        "harness — not strict-validation; a permissive {'type': 'object'} "
        "schema is synthesised when --schema is absent). Malformed-JSON "
        "responses cause exit code 1 with raw text on stdout for caller "
        "recovery — useful for shell scripts gating on "
        "`if swarph 'x' --json; then ...`. Full Pydantic validation lands "
        "in Phase 5+.",
    )
    p.add_argument(
        "--schema",
        default=None,
        help="Path to a JSON Schema file. Implies --json. v0.1.0 uses the "
        "schema only as the harness trigger; full Pydantic validation lands "
        "in Phase 5+.",
    )
    p.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress the per-call attribution footer on stderr.",
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"swarph-cli {__version__}",
    )
    return p


def _print_banner() -> int:
    print(_BANNER.format(version=__version__), file=sys.stderr)
    print(_verbs_block(), file=sys.stderr)
    return 0


def _load_schema(path: Optional[str]) -> Optional[dict]:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        print(f"swarph: --schema file not found: {path}", file=sys.stderr)
        sys.exit(2)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"swarph: --schema file is not valid JSON: {exc}", file=sys.stderr)
        sys.exit(2)


async def _run_one_shot(args: argparse.Namespace) -> int:
    # Local import so unit tests of the CLI shape don't drag in the
    # full SwarphCall wiring + Gemini SDK on import.
    from swarph_mesh import ChatMessage, SwarphCall

    caller = args.caller or default_caller()
    json_schema = _load_schema(args.schema) or ({"type": "object"} if args.json else None)

    try:
        # SwarphCall construction enforces caller convention via
        # swarph_shared.validate_caller — raises ValueError on
        # invalid slugs. Keep inside try/except so a bad --caller
        # argument exits 1 with a friendly error rather than dumps
        # a traceback.
        sc = SwarphCall(
            provider=args.provider,
            caller=caller,
            model=args.model,
        )
        resp = await sc.chat(
            messages=[ChatMessage(role="user", content=args.prompt)],
            system_prompt=args.system,
            json_schema=json_schema,
            temperature=args.temperature,
            max_tokens=args.max_tokens,
        )
    except Exception as exc:
        print(f"swarph: call failed: {exc}", file=sys.stderr)
        return 1

    # JSON mode prints parsed dict (pretty) when available; falls back
    # to raw text + error_class footer when the harness couldn't parse.
    if json_schema is not None and resp.parsed is not None:
        print(json.dumps(resp.parsed, indent=2, sort_keys=True))
    else:
        print(resp.text)

    if not args.quiet:
        # ``$0`` displays the subscription-path / free-tier case
        # (adapter returns exactly 0.0); ``$0.0000`` displays a
        # tiny-but-real API cost. Future adapters that introduce
        # float drift around zero (e.g., 1e-12 due to multiplier
        # rounding) would flip the display spuriously to
        # ``$0.0000`` — audit + tighten the threshold if that bites
        # (drop PR #1 review observation #2, DM #681).
        cost_str = f"${resp.cost_usd:.4f}" if resp.cost_usd > 0 else "$0"
        attribution = (
            f"# {resp.input_tokens}+{resp.output_tokens}t  "
            f"{cost_str}  {resp.duration_s:.2f}s  caller={caller}  "
            f"provider={args.provider}"
        )
        if resp.cached:
            attribution += "  (cached)"
        if resp.error_class:
            attribution += f"  error_class={resp.error_class}"
        print(attribution, file=sys.stderr)

    return 0 if resp.error_class is None else 1


def _dispatch_verb(verb: str, verb_argv: list[str]) -> int:
    """Lazy-import the verb's handler and run it.

    Lazy import keeps the one-shot path's import surface minimal —
    callers who never use ``swarph import`` don't pay the parser
    package's import cost.
    """
    handler_path = _VERB_HANDLERS[verb]
    module_path, func_name = handler_path.rsplit(".", 1)
    import importlib

    mod = importlib.import_module(module_path)
    handler = getattr(mod, func_name)
    return handler(verb_argv)


_VERB_SHAPE = re.compile(r"^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*$")


def _looks_like_a_mistyped_verb(token: str) -> bool:
    """True for a lone verb-shaped word that is not a known verb.

    Deliberately narrow: anything with whitespace, uppercase, punctuation or a
    leading `-` is prompt-or-flag and passes through untouched.
    """
    return token not in _VERB_HANDLERS and bool(_VERB_SHAPE.match(token))


def _reject_unknown_verb(token: str) -> int:
    """Fail fast with directions -- never a silent billed prompt."""
    import difflib

    print(f"swarph: unknown verb {token!r}", file=sys.stderr)
    close = difflib.get_close_matches(token, _VERB_HANDLERS, n=3, cutoff=0.6)
    if close:
        print("  did you mean:  " + "  ".join(f"swarph {c}" for c in close),
              file=sys.stderr)
    else:
        # Most near-misses are SUBcommands of a verb (`inbox` -> `mesh inbox`),
        # which no top-level match can surface. Point at the verb list instead.
        print("  it may be a subcommand -- try:  swarph --help", file=sys.stderr)
        print("  verbs: " + ", ".join(sorted(_VERB_HANDLERS)), file=sys.stderr)
    print(f"  to send {token!r} as a prompt:  swarph -- {token}", file=sys.stderr)
    return 2


def _limit_status(exc: subprocess.TimeoutExpired) -> int:
    """One sentence, then 124. No traceback. Dreaming does not use this code."""
    sentence = proc_limit.command_sentence(exc.cmd, exc.timeout)
    if sys.platform == "win32" and proc_limit.command_is_git(exc.cmd):
        sentence += (
            " On Windows the end is a hard kill, so index.lock may still be there."
        )
    print_safe(sentence, file=sys.stderr, flush=True)
    return proc_limit.LIMIT_RC


def main(argv: Optional[list[str]] = None) -> int:
    # Windows cp1252/IBM437 consoles raise on non-ASCII print otherwise (#125/#725).
    configure_stdio()
    try:
        return _main_dispatch(argv)
    except subprocess.TimeoutExpired as exc:
        return _limit_status(exc)


def _main_dispatch(argv: Optional[list[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    # Verb dispatch — first positional arg may be a known verb keyword.
    # If so, route the rest to that verb's handler. Otherwise fall
    # through to the one-shot path.
    if argv and argv[0] in _VERB_HANDLERS:
        try:
            return _dispatch_verb(argv[0], argv[1:])
        except GatewayNotConfigured as exc:
            print(f"swarph: {exc}", file=sys.stderr)
            return 2

    # A bare identifier-shaped first token is a MISTYPED VERB, not a prompt.
    # Without this guard `swarph inbox` (the real verb is `swarph mesh inbox`)
    # falls straight through to the one-shot path as prompt="inbox" and BILLS a
    # provider call to answer a question nobody asked -- silently, with a
    # plausible-looking answer. Reported by peer cell droplet 2026-07-26.
    # Real one-shot prompts are sentences; `--` is the escape hatch for the rare
    # single-word prompt (`swarph -- inbox`).
    if argv and _looks_like_a_mistyped_verb(argv[0]):
        if not _credential_args.VERBS.isdisjoint(argv):
            return _credential_args.refuse()
        return _reject_unknown_verb(argv[0])

    args = _credential_args.parse_for_dispatch(_build_parser, argv)
    if args is None:
        return 2

    if args.prompt is None:
        return _print_banner()

    return asyncio.run(_run_one_shot(args))


if __name__ == "__main__":
    raise SystemExit(main())
