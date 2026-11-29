"""``swarph install-wake-hook`` — board card #482 silent-wake hook bundle.

Installs a session-start hook that gives the cell a DM wake path, with the
product decided by WHERE THE WAKE LIVES (the card's accepted two-valued
design), not by which harness happens to be detected:

* ``claude`` / ``codex`` → ARM-INSTRUCTION: the session-start hook emits
  the watch pipeline (``tail -F inbox.log | dm_notify_filter``) as session
  context so the agent arms it as a background watch.
* ``cursor`` → ARM-INSTRUCTION, same tail pipeline as claude/codex, written
  to ``~/.cursor/hooks.json``. The wake is the session-armed tail. A
  missing or stale sidecar inbox.log is said loudly in the session context.
* unknown / undetectable harness → LOUD REFUSAL: nonzero exit, nothing
  written. A silent no-op here would manufacture exactly the
  armed-looking-but-deaf cell this card exists to eliminate.

Hook config targets:
* claude  → ``~/.claude/settings.json``  ``hooks.SessionStart``
* codex   → ``~/.codex/hooks.json``      ``hooks.SessionStart``
* cursor  → ``~/.cursor/hooks.json``     ``hooks.sessionStart`` (canonical
  ``{"version": 1, "hooks": {...}}`` schema — a bare top-level
  ``sessionStart`` is measured inert at project scope on the cursor
  membrane, card #567; owned legacy bare entries are migrated away)

Idempotent, ``--uninstall``, ``--dry-run`` — same operator contract as
``swarph install-hook``. The installed command pins the current Python
interpreter (Windows PATH may retain an obsolete ``swarph`` launcher after
a pipx migration; presence on PATH is not a liveness proof).
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any, Optional

from swarph_cli.cell import _atomic_write_text
from swarph_cli.commands.hook_interpreter import hook_interpreter, refuse_unless_importable
from swarph_cli.commands.wake_hook_output import _tmux_session_cell


_VERB = "wake-hook-output"
_KNOWN_HARNESSES = ("claude", "codex", "cursor", "muse", "antigravity")


def _command(
    harness: str, cell: Optional[str] = None, *, windows: bool = False
) -> str:
    interpreter = hook_interpreter()
    # Hook runners use the POSIX command on Unix and commandWindows on
    # Windows.  POSIX quoting produces a literal leading apostrophe in
    # PowerShell, so keep the Windows form separately and use native
    # double-quoted executable syntax there.
    executable = f'"{interpreter}"' if windows else shlex.quote(interpreter)
    cmd = f"{executable} -m swarph_cli {_VERB} --harness {harness}"
    if cell:
        cell_arg = f'"{cell}"' if windows else shlex.quote(cell)
        cmd += f" --cell {cell_arg}"
    return cmd


def _config_path(harness: str, scope: str) -> Path:
    if scope == "project":
        base = Path.cwd()
    else:
        base = Path.home()
    if harness == "claude":
        return base / ".claude" / "settings.json"
    if harness == "codex":
        return base / ".codex" / "hooks.json"
    if harness == "cursor":
        return base / ".cursor" / "hooks.json"
    if harness == "muse":
        return base / ".config" / "muse" / "settings.json"
    if harness == "antigravity":
        if scope == "project":
            return base / ".agents" / "hooks.json"
        return base / ".gemini" / "config" / "hooks.json"
    raise ValueError(f"install-wake-hook: unknown harness {harness!r}")



def _read_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"swarph install-wake-hook: {path} is not valid JSON: {exc}. "
            "Refusing to overwrite — fix the file first."
        )
    if not isinstance(value, dict):
        raise SystemExit(
            f"swarph install-wake-hook: {path} must contain a JSON object — "
            "refusing to overwrite."
        )
    return value


def _event_key(harness: str) -> tuple[str, ...]:
    """Path to the hook list inside the config, per harness schema."""
    if harness in ("claude", "codex", "muse"):
        return ("hooks", "SessionStart")
    if harness == "antigravity":
        return ("swarph-wake-hook", "PreInvocation")
    # cursor: the documented schema is {"version": 1, "hooks": {...}} and
    # cursor-win measured a project-scope BARE file (events at top level)
    # producing zero hook executions (card #567, DM 27104). Write canonical.
    return ("hooks", "sessionStart")


_LEGACY_CURSOR_EVENT_KEY = ("sessionStart",)


def _is_owned_entry(entry: Any) -> bool:
    """Detect a swarph wake-hook entry by the baked-in verb."""
    if not isinstance(entry, dict):
        return False
    if _VERB in str(entry.get("command", "")):
        return True
    # claude/codex shape: {"matcher": ..., "hooks": [{"type": "command", ...}]}
    hooks = entry.get("hooks")
    if isinstance(hooks, list):
        return any(
            isinstance(h, dict) and _VERB in str(h.get("command", ""))
            for h in hooks
        )
    return False


def _new_entry(harness: str, cell: Optional[str] = None) -> dict[str, Any]:
    cmd = _command(harness, cell)
    if harness == "cursor":
        return {"command": cmd}
    if harness == "antigravity":
        return {"type": "command", "command": cmd, "timeout": 10}
    hook: dict[str, Any] = {"type": "command", "command": cmd, "timeout": 10}
    if harness == "codex":
        hook["commandWindows"] = _command(harness, cell, windows=True)
    return {
        "matcher": "",
        "hooks": [hook],
    }



def _get_list(config: dict[str, Any], harness: str) -> list[Any]:
    node: Any = config
    keys = _event_key(harness)
    for key in keys[:-1]:
        node = node.setdefault(key, {})
        if not isinstance(node, dict):
            raise SystemExit(
                f"swarph install-wake-hook: config key {key!r} is not an "
                "object — refusing to overwrite. Fix the file first."
            )
    entries = node.setdefault(keys[-1], [])
    if not isinstance(entries, list):
        raise SystemExit(
            f"swarph install-wake-hook: config key {keys[-1]!r} is not an "
            "array — refusing to overwrite. Fix the file first."
        )
    return entries


def _drop_legacy_owned(config: dict[str, Any], harness: str) -> bool:
    """Remove OUR entries from a superseded location.

    cursor installs predating card #567 wrote a bare top-level
    ``sessionStart`` list — measured inert at project scope on the cursor
    membrane. Leaving the dead copy next to the canonical one invites a
    future reader to conclude the wake is armed twice (or once, in the
    place nothing reads). Foreign entries in the legacy location are not
    ours to touch: a user-scope bare sessionStart HAS been observed firing,
    so deleting what we do not own could break a working hook.
    """
    if harness != "cursor":
        return False
    node = config.get(_LEGACY_CURSOR_EVENT_KEY[0])
    if not isinstance(node, list):
        return False
    kept = [e for e in node if not _is_owned_entry(e)]
    if len(kept) == len(node):
        return False
    if kept:
        config[_LEGACY_CURSOR_EVENT_KEY[0]] = kept
    else:
        del config[_LEGACY_CURSOR_EVENT_KEY[0]]
    return True


def _install(
    config: dict[str, Any], harness: str, cell: Optional[str] = None
) -> tuple[dict[str, Any], bool]:
    config = dict(config)
    changed = _drop_legacy_owned(config, harness)
    if harness == "cursor":
        if config.get("version") is None:
            config["version"] = 1
            changed = True
    entries = _get_list(config, harness)
    owned = [i for i, e in enumerate(entries) if _is_owned_entry(e)]
    new_entry = _new_entry(harness, cell)
    if owned:
        first = owned[0]
        if entries[first] == new_entry and len(owned) == 1:
            return config, changed
        entries[first] = new_entry
        for idx in reversed(owned[1:]):
            del entries[idx]
        return config, True
    entries.append(new_entry)
    return config, True


_WAIT_STOP_HOOK_KEY = "swarph-mesh-wait-stop"


def _wait_stop_command(
    cell: Optional[str] = None,
    *,
    max_wait_s: int = 1500,
    windows: bool = False,
) -> str:
    interpreter = hook_interpreter()
    executable = f'"{interpreter}"' if windows else shlex.quote(interpreter)
    cmd = f"{executable} -m swarph_cli {_VERB} --harness antigravity --event stop"
    if cell:
        cell_arg = f'"{cell}"' if windows else shlex.quote(cell)
        cmd += f" --cell {cell_arg}"
    if max_wait_s != 1500:
        cmd += f" --max-wait-s {max_wait_s}"
    return cmd


def _new_wait_stop_entry(
    cell: Optional[str] = None, *, max_wait_s: int = 1500
) -> dict[str, Any]:
    return {
        "type": "command",
        "command": _wait_stop_command(cell=cell, max_wait_s=max_wait_s),
        "timeout": 10,
    }


def _install_wait_stop(
    config: dict[str, Any],
    cell: Optional[str] = None,
    *,
    max_wait_s: int = 1500,
) -> tuple[dict[str, Any], bool]:
    config = dict(config)
    raw_block = config.get(_WAIT_STOP_HOOK_KEY)
    if raw_block is not None and not isinstance(raw_block, dict):
        raise SystemExit(
            f"swarph install-wake-hook: config key {_WAIT_STOP_HOOK_KEY!r} is not an "
            "object — refusing to overwrite. Fix the file first."
        )
    hook_block = dict(raw_block) if raw_block is not None else {}
    raw_entries = hook_block.get("Stop")
    if raw_entries is not None and not isinstance(raw_entries, list):
        raise SystemExit(
            "swarph install-wake-hook: config key 'Stop' is not an "
            "array — refusing to overwrite. Fix the file first."
        )
    entries = list(raw_entries) if raw_entries is not None else []
    new_entry = _new_wait_stop_entry(cell=cell, max_wait_s=max_wait_s)
    owned = [i for i, e in enumerate(entries) if _is_owned_entry(e)]
    if owned:
        first = owned[0]
        if entries[first] == new_entry and len(owned) == 1:
            return config, False
        entries[first] = new_entry
        for idx in reversed(owned[1:]):
            del entries[idx]
        hook_block["Stop"] = entries
        config[_WAIT_STOP_HOOK_KEY] = hook_block
        return config, True
    entries.append(new_entry)
    hook_block["Stop"] = entries
    config[_WAIT_STOP_HOOK_KEY] = hook_block
    return config, True


def _uninstall_wait_stop(config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    raw_block = config.get(_WAIT_STOP_HOOK_KEY)
    if not isinstance(raw_block, dict):
        return dict(config), False
    raw_entries = raw_block.get("Stop")
    if not isinstance(raw_entries, list):
        return dict(config), False
    owned = [i for i, e in enumerate(raw_entries) if _is_owned_entry(e)]
    if not owned:
        return dict(config), False
    kept = [e for e in raw_entries if not _is_owned_entry(e)]
    config = dict(config)
    hook_block = dict(raw_block)
    if kept:
        hook_block["Stop"] = kept
        config[_WAIT_STOP_HOOK_KEY] = hook_block
    else:
        hook_block.pop("Stop", None)
        if hook_block:
            config[_WAIT_STOP_HOOK_KEY] = hook_block
        else:
            config.pop(_WAIT_STOP_HOOK_KEY, None)
    return config, True


def _uninstall(config: dict[str, Any], harness: str) -> tuple[dict[str, Any], bool]:
    config = dict(config)
    changed = _drop_legacy_owned(config, harness)
    keys = _event_key(harness)
    node: Any = config
    for key in keys[:-1]:
        node = node.get(key)
        if not isinstance(node, dict):
            return config, changed
    entries = node.get(keys[-1])
    if not isinstance(entries, list):
        return config, changed
    owned = [i for i, e in enumerate(entries) if _is_owned_entry(e)]
    if not owned:
        return config, changed
    for idx in reversed(owned):
        del entries[idx]
    return config, True


def _detect_harness() -> Optional[str]:
    """Best-effort detection from the environment the installer runs in.

    Explicit ``--harness`` always wins; detection exists so the common
    invocation (run from inside the harness being armed) needs no flag.
    Ambiguous or empty detection returns None → loud refusal.
    """
    import os

    env = os.environ
    if env.get("CURSOR_DATA_DIR") or env.get("CURSOR_SESSION_ID"):
        return "cursor"
    if env.get("CLAUDE_CODE_ENTRYPOINT") or env.get("CLAUDECODE"):
        return "claude"
    if env.get("CODEX_CI") or env.get("CODEX_SANDBOX"):
        return "codex"
    if env.get("MUSE_CODE") or env.get("MUSE_SESSION_ID") or env.get("MUSE"):
        return "muse"
    if (
        env.get("ANTIGRAVITY_AGENT")
        or env.get("ANTIGRAVITY_CLI")
        or env.get("ANTIGRAVITY_WORKSPACE")
        or env.get("GEMINI_CLI_SESSION")
    ):
        return "antigravity"
    return None



_USAGE = """\
Usage:
  swarph install-wake-hook [--harness claude|codex|cursor|muse|antigravity]
                           [--scope user|project] [--uninstall] [--dry-run]
                           [--wait-stop] [--max-wait-s N]


Installs the silent-wake session-start hook (board card #482). The product
depends on where the wake lives: claude, codex, and cursor get an
arm-instruction (the tail -F inbox.log | dm_notify_filter watch). Cursor
emits that pipeline as session context and says loudly when the sidecar
inbox.log is missing or stale. Unknown harnesses are refused loudly.
--cell is refused with --scope user (card #527): a baked cell name in a
box-global file arms one cell's wake for every session on the box and
silently evicts the last installed cell's. Omit --cell and the hook
resolves the cell at runtime from the tmux session name.
With --harness antigravity --wait-stop, installs (or removes) the
swarph-mesh-wait-stop Stop hook to keep `swarph mesh wait --once` armed.
"""


def run_install_wake_hook(argv: Optional[list[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[2:]

    p = argparse.ArgumentParser(prog="swarph install-wake-hook")
    p.add_argument("--harness", default=None, help="target harness (default: detect)")
    p.add_argument(
        "--cell",
        default=None,
        help="cell name to bake into the hook command (default: the hook "
        "resolves the tmux session name, then $SWARPH_SELF, then cwd "
        "discovery, at fire time). Valid only with --scope project — "
        "a baked name in a box-global file is refused (card #527)",
    )
    p.add_argument("--scope", choices=("user", "project"), default="user")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--wait-stop",
        action="store_true",
        help="for --harness antigravity, install (or uninstall) the "
        "swarph-mesh-wait-stop Stop hook keeping `swarph mesh wait --once` armed",
    )
    p.add_argument(
        "--max-wait-s",
        type=int,
        default=1500,
        help="positive integer max-wait-s passed to the wait-stop hook (default: 1500)",
    )

    if not argv and not sys.stdin.isatty():
        print(_USAGE, file=sys.stderr)
        return 0

    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    if args.max_wait_s <= 0:
        print(
            "swarph install-wake-hook: LOUD REFUSAL — --max-wait-s must be a "
            f"positive integer (got {args.max_wait_s}). Nothing was written.",
            file=sys.stderr,
        )
        return 2

    harness = (args.harness or "").strip().lower() or _detect_harness()
    if harness not in _KNOWN_HARNESSES:
        print(
            "swarph install-wake-hook: LOUD REFUSAL — "
            + (
                f"unsupported harness {args.harness!r}. "
                if args.harness
                else "could not detect the harness from this environment. "
            )
            + f"Known harnesses: {', '.join(_KNOWN_HARNESSES)}. "
            "Nothing was written. A silent no-op here would manufacture an "
            "armed-looking-but-deaf cell, which is the failure this card "
            "exists to eliminate. Pass --harness explicitly if detection "
            "missed, or arm a watch manually.",
            file=sys.stderr,
        )
        return 2

    if args.wait_stop and harness != "antigravity":
        print(
            "swarph install-wake-hook: LOUD REFUSAL — --wait-stop is only "
            f"supported for --harness antigravity (got {harness!r}). "
            "Nothing was written.",
            file=sys.stderr,
        )
        return 2

    target = _config_path(harness, args.scope)

    # Card #527 task 2: the verb has BOTH facts at install time and must
    # check the pair. A per-cell name baked into a BOX-GLOBAL file is a
    # fleet-wide misconfiguration with a single-cell author: every session
    # on the box is told to tail one arbitrary cell's inbox, and the next
    # cell's install silently evicts the last (measured live: gpt-ops
    # 14:03, cursor-lin 14:48, mistral 08:55 — three evictions, zero
    # notifications). Compare PATHS, not flags: --scope project run from
    # the box's home directory lands on the SAME box-global file (a cell
    # whose cell.yaml cwd IS the home directory would otherwise become
    # the next evictor while following the guide's own advice). Runtime
    # resolution (task 1) makes box-global installs correct WITHOUT a
    # baked name.
    if (
        args.cell
        and not args.uninstall
        and target == _config_path(harness, "user")
    ):
        print(
            "swarph install-wake-hook: LOUD REFUSAL — --cell with a "
            f"box-global target ({target}) arms ONE cell's wake in a file "
            "EVERY session on the box reads, and silently evicts the "
            "previously installed cell's (card #527). The two valid "
            "combinations: a box-global install WITHOUT --cell (the hook "
            "resolves the cell at runtime from the tmux session name), or "
            "--scope project WITH --cell run from a directory that is NOT "
            "the box's home (a per-project file only that project's "
            "sessions read). Nothing was written.",
            file=sys.stderr,
        )
        return 2

    # Card #527 review (lab-ovh): a baked --cell that disagrees with the
    # installer's own resolving tmux session is very likely a
    # self-misconfiguration — at runtime a resolving session OUTRANKS the
    # baked name, so the request can never take effect for those sessions.
    # WARNING, not refusal: an orchestrator installing another cell's
    # project hook from its own session is legitimate (readers in the
    # target cell's tmux resolve themselves and agree), so refusing here
    # would block a valid use.
    if args.cell and not args.uninstall:
        tmux = _tmux_session_cell()
        if tmux is not None and tmux[0] != args.cell:
            print(
                f"swarph install-wake-hook: WARNING — you are installing "
                f"--cell {args.cell} from a session that resolves to "
                f"{tmux[0]} ({tmux[1]}). At runtime a resolving tmux "
                "session outranks the baked name (card #527): sessions "
                "whose tmux name is a known cell will run as THEMSELVES, "
                f"not as {args.cell}. If you are installing your own hook, "
                "the name you baked is not yours.",
                file=sys.stderr,
            )

    if not args.dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
    before = _read_config(target)

    if args.wait_stop:
        if args.uninstall:
            after, changed = _uninstall_wait_stop(before)
            action = "uninstall"
        else:
            after, changed = _install_wait_stop(
                before, cell=args.cell, max_wait_s=args.max_wait_s
            )
            action = "install"
    elif args.uninstall:
        after, changed = _uninstall(before, harness)
        action = "uninstall"
    else:
        after, changed = _install(before, harness, cell=args.cell)
        action = "install"

    if args.dry_run:
        print("# swarph install-wake-hook --dry-run", file=sys.stderr)
        print(f"#   harness: {harness}", file=sys.stderr)
        print(f"#   target:  {target}", file=sys.stderr)
        print(f"#   action:  {action}", file=sys.stderr)
        print(f"#   changed: {changed}", file=sys.stderr)
        if changed:
            print(json.dumps(after, indent=2, sort_keys=True))
        return 0

    if not changed:
        print(
            f"swarph install-wake-hook: no change needed at {target} "
            "(wake hook already in desired state).",
            file=sys.stderr,
        )
        return 0

    payload = json.dumps(after, indent=2, sort_keys=True) + "\n"
    if not args.uninstall:
        refuse_unless_importable(hook_interpreter())
    _atomic_write_text(target, payload)
    # ASSERT THE ARTIFACT CHANGED AT THE STEP THAT CHANGES IT (card #527
    # task 3): "installed" is a claim about the filesystem and must be
    # checked against it. Three specimens of report-success-change-nothing
    # shipped before this assert existed, and cursor-lin's ran in the
    # RELEASED 0.44.0 wheel — version skew cannot explain it. A slow
    # external revert can still escape a check taken this close to the
    # write; what this catches is the write that never landed at all.
    try:
        landed = target.read_text(encoding="utf-8")
    except OSError as exc:
        print(
            f"swarph install-wake-hook: WRITE DID NOT LAND — cannot re-read "
            f"{target} after writing ({exc}). The {action} is NOT in effect. "
            "Investigate what owns that file before retrying.",
            file=sys.stderr,
        )
        return 2
    if landed != payload:
        print(
            f"swarph install-wake-hook: WRITE DID NOT LAND — {target} "
            "re-reads as different content than was written. Something on "
            f"this box reverted or swallowed the {action}; it is NOT in "
            "effect. Investigate what owns that file before retrying.",
            file=sys.stderr,
        )
        return 2
    print(f"swarph install-wake-hook: {action}ed at {target}.", file=sys.stderr)
    if action == "install":
        if args.wait_stop:
            product = (
                "wait-stop (the Antigravity Stop hook keeps `swarph mesh wait --once` "
                "armed before going idle)"
            )
        else:
            product = (
                "arm-instruction (the session-start hook emits the "
                "tail -F inbox.log | dm_notify_filter watch as session context)"
                if harness in ("claude", "codex", "muse", "cursor")
                else "verify-and-report (the session-start hook checks the "
                "swarph monitor's push sink and says loudly if none exists)"
            )
        print(f"Product for {harness}: {product}.", file=sys.stderr)
        print(
            "Complement: card #487 covers the armed watch going silent "
            "MID-SESSION; this hook covers session start only. Neither "
            "substitutes for the other.",
            file=sys.stderr,
        )
        if harness == "cursor":
            # cursor-win measured (card #567, DM 27104): the cursor hook
            # table loads at session start only — no hot reload. An install
            # reported as landed is still inert in every open session.
            print(
                "NOTE: cursor loads the hook table at session start — "
                "already-open sessions keep the pre-edit table. Open a "
                "FRESH chat before testing.",
                file=sys.stderr,
            )
    return 0
