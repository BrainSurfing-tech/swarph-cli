"""``swarph spawn <role-or-path>`` — Phase 7 operator-tooling layer (v0.6.0).

Wraps ``claude`` with the three R5/R7 disambiguation flags caught in
substrate-doc R7 §11.1.1 R5 + §11.1.7:

* ``--name <role>``                — display name for ``/resume`` picker
* ``--session-id <uuid>``          — pinned UUID; resume across spawns
* ``--append-system-prompt <text>``— starter prompt injected without manual paste

Exec-replaces the current process so the spawned ``claude`` session
inherits stdio + signal handling cleanly. v0.6 supports ``provider:
claude`` only; non-Claude provider spawn lands in v0.7+ alongside the
``swarph-shared`` cell.yaml format migration (per R7 §11.1.5 (O5)).

This is intentionally a thin wrapper. The substrate primitive
(R7 §11.1.7 substrate layer — S-G ``GET /peers/<peer-id>/spawn-context``)
is NOT consumed in v0.6; v0.7 will add an optional HTTP polling
fallback so cells can bootstrap without a local cell.yaml file. The
``--onboarding mesh-gateway://...`` URL form is parsed in v0.6 but
returns NotImplementedError, so v0.6→v0.7 is a no-flag-change upgrade
for users (alpha #891 D2).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import site
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Callable, Optional
import swarph_cli.proc_limit as proc_limit

try:
    import pwd
except ImportError:  # Windows has no passwd database
    pwd = None  # type: ignore[assignment]
from urllib.parse import quote, unquote

from swarph_cli import __version__
from swarph_cli.pane_probe import PANE_PREDICATES, pane_state as membrane_pane_state
from swarph_cli.cell import (
    Cell,
    CellError,
    discover_cell_in_cwd,
    is_mesh_gateway_url,
    load_cell,
    load_or_create_session_id,
    read_starter_prompt,
    resolve_cell_path,
)
from swarph_shared.subprocess_env import scrub_env_for_subprocess
from swarph_shared.cell import validate_uuid_str


_BANNER = """\
      ╭───╮
      │ ◉ │
   ╭──┴───┴──╮
   │  swarph │  v{version}
   ╰──┬───┬──╯       spawn │ chat │ daemon
      │ ◉ │
      ╰───╯
"""


_USAGE = """\
Usage:
  swarph spawn [<role-or-path>] [--onboarding PATH-OR-URL]
               [--dry-run] [--no-starter] [--print-id] [--print-resolved]
               [-- provider-extra-args...]

Resolution (first match wins):
  --onboarding <path-or-url>      explicit override
  <role>                          ~/.config/swarph/cells/<role>.yaml
  <path>.yaml                     literal path
  ./cell.yaml                     auto-discovered if no positional given
  mesh-gateway://...              v0.7+ — returns NotImplementedError now

Flags:
  --dry-run        Print the resolved provider command + cell summary; no exec
  --no-starter     Skip starter-prompt injection even if cell.yaml sets one
  --print-id       Print resolved session-id to stdout before exec (useful
                   for shell scripts capturing the UUID for later resume)

Anything after a literal `--` is passed through to the provider CLI unchanged
(e.g. `swarph spawn lab -- --resume` to force the Claude resume picker).
"""


# Codex-specific org-scoping keys NOT covered by the shared billing denylist
# (scrub_env_for_subprocess already strips OPENAI_API_KEY / OPENAI_API_BASE /
# OPENAI_BASE_URL via its explicit set + *_BASE_URL/*_API_KEY suffix sweep, and
# CODEX_API_KEY via the *_API_KEY suffix). These two route billing to a specific
# org rather than redirect the endpoint, so they live as a codex-layer extra on
# top of the canonical scrub.
_CODEX_EXTRA_LEAK_KEYS = (
    "OPENAI_ORG_ID",
    "OPENAI_ORGANIZATION",
)

_CODEX_SANDBOX_VALUES = frozenset({"workspace-write", "read-only"})
_CODEX_DEFAULT_SANDBOX = "workspace-write"
_CODEX_DEFAULT_APPROVAL = "on-request"
#: The values codex 0.172 accepts for ``-a``. A cell opts into ``never`` with
#: ``approval_policy: never``; omitting it keeps on-request. Passthrough cannot
#: do it: codex refuses a second ``-a``.
_CODEX_APPROVAL_VALUES = ("on-request", "never")
_CODEX_PRINT_ID_NOTE = "codex: fresh-session-per-spawn, no pinned id"


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="swarph spawn",
        description=(
            "Spawn a long-lived claude session as a named mesh cell. "
            "Pins display-name + session-id + starter prompt per R7 §11.1.7."
        ),
        add_help=True,
    )
    p.add_argument(
        "role_or_path",
        nargs="?",
        default=None,
        help="Role name (resolved against ~/.config/swarph/cells/) "
        "or explicit cell.yaml path. Omit to auto-discover ./cell.yaml.",
    )
    p.add_argument(
        "--onboarding",
        default=None,
        help="Explicit cell.yaml path or v0.7+ "
        "mesh-gateway://peers/<peer-id>/spawn-context URL. Overrides the "
        "positional argument and auto-discovery.",
    )
    p.add_argument(
        "--cell",
        default=None,
        help="Alias for --onboarding kept for ergonomic shell use.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved claude command + cell summary; do not exec.",
    )
    p.add_argument(
        "--os-user-handoff",
        action="store_true",
        help="Internal. This spawn was already handed across sudo to os_user. "
        "A second hand-off is refused so two cell yamls cannot sudo each other.",
    )
    p.add_argument(
        "--approval-policy",
        default=None,
        help="codex only: the -a value for this launch (on-request or never). "
        "An os_user hand-off passes the caller's cell.yaml value here and on to "
        "the pane. Refused when the cell's own cell.yaml also sets approval_policy "
        "(#1934).",
    )
    p.add_argument("--model", help="Codex model from the caller-side cell stub.")
    p.add_argument("--session-id", help="Codex rollout UUID from the caller-side cell stub.")
    p.add_argument("--os-user-pane", action="store_true", help=argparse.SUPPRESS)
    p.add_argument(
        "--no-starter",
        action="store_true",
        help="Skip --append-system-prompt injection even if cell.yaml sets "
        "starter_prompt_path. Useful when commander wants a clean "
        "starter prompt for one specific spawn.",
    )
    p.add_argument(
        "--print-id",
        action="store_true",
        help="Print resolved session-id to stdout before exec.",
    )
    p.add_argument(
        "--print-resolved",
        action="store_true",
        help="Print the resolved provider argv + swarph-added env as JSON "
        "and exit without exec (channel validation runs first; an invalid "
        "channel exits non-zero naming the field). Named --print-resolved, "
        "not --print, because argparse prefix-matching would route a bare "
        "--print to --print-id and proceed to a REAL launch.",
    )
    p.add_argument(
        "--new-instance",
        action="store_true",
        help="Mint a fresh UUID for this spawn AND auto-allocate the "
        "next free <role>-N slot for sibling persistence (v0.7 PR-B). "
        "Use for sibling-spawn (e.g., a second alpha+beta drop-on-meta-edge "
        "instance on the same host). The base sidecar is NOT touched, so "
        "re-resume of the original session still works without this flag. "
        "The sibling persists at <role>-N.session-id and is resumable via "
        "`swarph spawn <role>-N` later. claude --name uses <role>-N for "
        "/resume picker disambiguation. Auto-suffix policy via "
        "next_free_slot_role() (slots 2-99). Per beta #892 B2 + B1.",
    )
    p.add_argument(
        "--no-banner",
        action="store_true",
        help="Suppress the swarph startup banner on stderr.",
    )
    return p


def _split_passthrough(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split argv on the first literal ``--`` separator."""
    if "--" not in argv:
        return argv, []
    idx = argv.index("--")
    return argv[:idx], argv[idx + 1:]


def _resolve_cell(args: argparse.Namespace) -> tuple[Cell, Optional[str]]:
    """Resolve cell.yaml + return (cell, requested_role).

    ``requested_role`` is the bare role name the user typed (or None
    if the user gave a literal path / used --onboarding / relied on
    cwd auto-discovery). Lets v0.7 PR-B distinguish ``swarph spawn
    lab-test`` from ``swarph spawn lab-test-2`` even when both
    resolve to the same cell.yaml — the former operates on slot 1,
    the latter on slot 2.
    """
    requested_role: Optional[str] = None
    explicit = args.onboarding or args.cell
    if explicit:
        if is_mesh_gateway_url(explicit):
            raise NotImplementedError(
                f"swarph spawn: --onboarding URL form ({explicit!r}) requires "
                "the v0.7+ S-G spawn-context endpoint integration. "
                "Use a local cell.yaml path for v0.6."
            )
        path = resolve_cell_path(explicit)
    elif args.role_or_path:
        if is_mesh_gateway_url(args.role_or_path):
            raise NotImplementedError(
                f"swarph spawn: mesh-gateway:// URL form requires v0.7+ "
                "S-G spawn-context endpoint integration. Use a local "
                "cell.yaml path for v0.6."
            )
        path = resolve_cell_path(args.role_or_path)
        # Track the role iff the user gave a bare role string (not a
        # literal path or `.` cwd token) — that's what slot-role
        # disambiguation cares about.
        if (
            args.role_or_path != "."
            and not args.role_or_path.endswith((".yaml", ".yml"))
            and "/" not in args.role_or_path
        ):
            requested_role = args.role_or_path
    else:
        discovered = discover_cell_in_cwd()
        if discovered is None:
            raise CellError(
                "swarph spawn: provide a role name, cell.yaml path, "
                "--onboarding PATH, or run from a directory containing "
                "./cell.yaml"
            )
        path = discovered
    return load_cell(path), requested_role


def _validate_routing(cell: Cell) -> None:
    """Validate optional ``cell.extra.routing`` against the spawn provider."""
    extra = cell.extra or {}
    routing = extra.get("routing")
    if routing is None:
        return
    if not isinstance(routing, dict):
        raise CellError(
            f"swarph spawn: cell.yaml `routing` must be a mapping, "
            f"got {type(routing).__name__}. See "
            f"research/swarph_cli/CELL_MEMBRANE_PHASE_0_RFC.md for the "
            f"valid v0 schema."
        )

    provider_native = {
        "claude": "anthropic",
        "muse": "anthropic",
        "codex": "codex",
        "antigravity": "antigravity",
        "cursor": "cursor",
        "opencode": "opencode",
        "copilot": "copilot",
    }.get(cell.provider)
    if provider_native is None:
        raise CellError(
            f"swarph spawn: provider {cell.provider!r} is not supported "
            "by this spawn membrane."
        )

    native = routing.get("native", provider_native)
    
    if cell.provider == "antigravity":
        if native in ("antigravity", "gemini"):
            return
        expected = "'antigravity' or 'gemini'"
    else:
        if native == provider_native:
            return
        expected = repr(provider_native)

    raise CellError(
        f"swarph spawn: cell.yaml `routing.native: {native!r}` does not "
        f"match provider {cell.provider!r}. Expected routing.native "
        f"{expected}, or omit the routing field."
    )


def _session_state_exists(session_id: str) -> bool:
    """True if Claude Code already has on-disk session state for this UUID.

    Closes v0.7.4 spawn-bug surfaced 2026-05-14 post-reboot (DM #1255):
    `claude --session-id <UUID>` rejects with "Session ID <UUID> is already
    in use" when session-state files exist on disk, even after reboot
    (files persist; the in-use check is filesystem-based not runtime-lock-
    based). Switching to `claude --resume <UUID>` is the correct semantic
    when the UUID's state already exists.

    Probes the three filesystem locations Claude Code stores per-session
    state in: ~/.claude/file-history/<UUID>, ~/.claude/session-env/<UUID>,
    and ~/.claude/projects/<project-hash>/<UUID>.jsonl (the latter
    discovered via glob since project-hash varies).
    """
    claude_dir = Path.home() / ".claude"
    if (claude_dir / "file-history" / session_id).exists():
        return True
    if (claude_dir / "session-env" / session_id).exists():
        return True
    projects_dir = claude_dir / "projects"
    if projects_dir.exists():
        for _ in projects_dir.glob(f"*/{session_id}.jsonl"):
            return True
    return False


def _base_pin_uuid(role: str) -> Optional[str]:
    """Read the base role's pinned UUID (the mitosis parent_session_id)."""
    from swarph_cli.cell import _read_session_sidecar, session_state_path
    uuid_str, _cwd = _read_session_sidecar(session_state_path(role))
    return uuid_str


def _record_mitosis_safe(
    cell: Cell,
    *,
    sidecar_role: str,
    effective_role: Optional[str],
    session_id: Optional[str],
    was_generated: bool,
) -> None:
    """Append a mitosis lineage record for a freshly-minted sibling.

    Spec §6: a true sibling is `was_generated and effective_role != sidecar_role`
    (base slot reuse has effective_role == sidecar_role). NEVER raises — capture
    partial-fail must not block the claude exec (spec §7); log + degrade.
    """
    if not (was_generated and effective_role and effective_role != sidecar_role):
        return
    try:
        from swarph_cli.capture import lineage
        cursor_path = cell.extra.get("cursor_path") if cell.extra else None
        lineage.record_mitosis(
            cell,
            child_role=effective_role,
            parent_role=sidecar_role,
            child_session_id=session_id,
            parent_session_id=_base_pin_uuid(sidecar_role),
            cursor_path=cursor_path,
        )
    except Exception as exc:  # never block the exec
        print(f"swarph spawn: mitosis lineage record failed (non-fatal): {exc}",
              file=sys.stderr)


def _current_tmux_session() -> Optional[str]:
    """Name of the tmux session this process runs inside, or None.

    $TMUX presence means we're in a pane; the session name comes from
    `tmux display-message`. Console (non-tmux) spawns return None.
    """
    if not os.environ.get("TMUX"):
        return None
    try:
        out = proc_limit.call(subprocess.run, 
            ["tmux", "display-message", "-p", "#S"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
         timeout=proc_limit.COMMAND_S, role="command", site="spawn.391")
    except subprocess.TimeoutExpired:
        print("swarph spawn: the live pin was not recorded", file=sys.stderr)
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    name = out.stdout.strip()
    return name or None


def _set_live_pin_safe(role: str) -> None:
    """Record this tmux session as the live holder of `role`'s pinned UUID.

    Feeds `swarph cell verify`'s double-resume probe (spec §4.4b). Only fires
    when spawning INSIDE tmux (the claude-tmux@.service path) — console
    spawns are untracked, per the one-launch-path discipline. No-ops if the
    cell was never hardened (no manifest). NEVER raises into the exec path.
    """
    try:
        holder = _current_tmux_session()
        if not holder:
            return
        from swarph_cli.capture import manifest
        manifest.set_live_pin(role, holder)
    except Exception as exc:  # never block the exec
        print(f"swarph spawn: live-pin record failed (non-fatal): {exc}",
              file=sys.stderr)


#: cell.yaml `channel:` values valid per provider. "off"/absent means no
#: channel for every provider. Anything else on an unlisted provider fails
#: closed (a channel the provider cannot consume would start a deaf cell).
_CLAUDE_CHANNELS = frozenset({"allowlisted", "dev"})
_MUSE_CHANNELS = frozenset({"ingress"})


# Providers whose spawn consumes $SWARPH_CHANNEL. Anything else ignores an
# inherited value (a Claude cell's shell carries allowlisted; spawning grok
# from it must not refuse). Measured 2026-10-01: 0.72.0 blamed cell.yaml
# for that env and exited on grok-researcher.yaml, which has no channel field.
_ENV_CHANNEL_PROVIDERS = frozenset({"claude", "muse"})


def _channel_where(source: str) -> str:
    """Name the place the mode came from. An env value must not read as cell.yaml."""
    if source == "env":
        return "SWARPH_CHANNEL"
    return "cell.yaml: 'channel'"


def _field_channel(cell: Cell) -> str:
    extra = getattr(cell, "extra", None) or {}
    value = extra.get("channel", "") if isinstance(extra, dict) else ""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CellError(
            f"cell.yaml: 'channel' must be a string; got "
            f"{type(value).__name__}."
        )
    return value


def _resolve_channel(cell: Cell) -> tuple[str, str]:
    """Effective channel mode and where it came from.

    ``$SWARPH_CHANNEL`` wins (incl. "off") only for providers that support
    it: claude (allowlisted/dev/off) and muse (ingress/off). Other providers
    ignore the inherited env, as before 0.72.0, and the cell.yaml field is
    still read. Returns ``(mode, source)`` with source ``env``, ``cell.yaml``,
    or ``""``. Never launches anything; callers validate.
    """
    env_mode = os.environ.get("SWARPH_CHANNEL") or ""
    provider = getattr(cell, "provider", None)
    # No provider attribute: the stamp probes construct a name-only cell.
    # Those are claude-shaped; the env still applies.
    if env_mode and (provider is None or provider in _ENV_CHANNEL_PROVIDERS):
        return env_mode, "env"
    field = _field_channel(cell)
    return field, ("cell.yaml" if field else "")


def _channel_marketplace_dir(source: str = "cell.yaml") -> Path:
    """Install location of the `swarph` Claude marketplace (the allowlist).

    Resolved through ~/.claude/plugins/known_marketplaces.json, the same
    registry claude reads — never a second hardcoded copy that drifts.
    ``source`` names env vs cell.yaml so a missing registry is not blamed
    on the file when the mode came from ``$SWARPH_CHANNEL``.
    """
    where = _channel_where(source)
    registry = Path.home() / ".claude" / "plugins" / "known_marketplaces.json"
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CellError(
            f"{where} 'allowlisted' needs the swarph marketplace, "
            f"but its registry is unreadable: {registry} ({exc})."
        ) from exc
    try:
        location = data["swarph"]["installLocation"]
    except (KeyError, TypeError) as exc:
        raise CellError(
            f"{where} 'allowlisted' needs the swarph marketplace, "
            f"but it is not registered in {registry}."
        ) from exc
    path = Path(location)
    if not path.is_dir():
        raise CellError(
            f"{where} 'allowlisted' needs the swarph marketplace "
            f"at {path}, which is not a directory."
        )
    return path


def _validate_channel(cell: Cell, mode: str, source: str = "cell.yaml") -> str:
    """Fail closed on any channel mode the provider cannot consume.

    Returns the mode unchanged. "" and "off" are valid everywhere (no-op).
    Raises CellError naming the source (``SWARPH_CHANNEL`` or the cell.yaml
    field) and the file, for a missing marketplace, so the operator fixes
    config, never debugs a deaf cell.
    """
    if mode in ("", "off"):
        return mode
    where = _channel_where(source)
    provider = cell.provider
    if provider == "claude":
        if mode not in _CLAUDE_CHANNELS:
            raise CellError(
                f"{where} {mode!r} is not valid for provider "
                f"'claude'. Valid values: {sorted(_CLAUDE_CHANNELS | {'off'})}."
            )
        if mode == "allowlisted":
            _channel_marketplace_dir(source)
        return mode
    if provider == "muse":
        if mode not in _MUSE_CHANNELS:
            raise CellError(
                f"{where} {mode!r} is not valid for provider "
                f"'muse'. Valid values: {sorted(_MUSE_CHANNELS | {'off'})}."
            )
        return mode
    raise CellError(
        f"{where} {mode!r} is only valid for providers "
        f"'claude' and 'muse'; provider is {provider!r}."
    )


def _build_claude_argv(
    cell: Cell,
    session_id: str,
    no_starter: bool,
    passthrough: list[str],
    effective_role: Optional[str] = None,
) -> list[str]:
    name_value = effective_role if effective_role is not None else cell.role
    # v0.7.5: auto-detect existing session state and switch from --session-id
    # (create-new-with-pinned-UUID semantic) to --resume (attach-to-existing
    # semantic). Both pass the same UUID; the verb determines whether claude
    # treats it as fresh-create vs resume-existing.
    if _session_state_exists(session_id):
        argv: list[str] = ["claude", "--name", name_value, "--resume", session_id]
    else:
        argv = ["claude", "--name", name_value, "--session-id", session_id]

    if not no_starter:
        starter = read_starter_prompt(cell)
        if starter:
            argv.extend(["--append-system-prompt", starter])

    argv.extend(passthrough)
    mode, source = _resolve_channel(cell)
    mode = _validate_channel(cell, mode, source)
    if mode == "allowlisted":
        argv.extend(["--channels", "plugin:swarph@swarph"])
    elif mode == "dev":
        argv.extend(["--dangerously-load-development-channels", "plugin:swarph@swarph"])
    return argv


def _codex_sandbox(cell: Cell) -> str:
    sandbox = getattr(cell, "sandbox", None) or _CODEX_DEFAULT_SANDBOX
    if sandbox not in _CODEX_SANDBOX_VALUES:
        raise CellError(
            f"cell.yaml: sandbox {sandbox!r} is not valid for provider "
            f"'codex'. Valid values: {sorted(_CODEX_SANDBOX_VALUES)}."
        )
    return sandbox


def _codex_approval(cell: Cell) -> str:
    policy = cell.extra.get("approval_policy", _CODEX_DEFAULT_APPROVAL)
    if policy not in _CODEX_APPROVAL_VALUES:
        raise CellError("cell.yaml: approval_policy must be on-request or never.")
    return policy


def _take_handoff_approval(cell: Cell, policy: Optional[str], handoff: bool) -> None:
    """Commander/lab set an os_user cell's approval_policy; the cell does not (#1934).

    The caller's cell.yaml is the admin's file. The outer spawn validates its
    ``approval_policy`` and passes it across sudo as ``--approval-policy``; the
    hand-off child validates it again and hands it to the pane's spawn, which
    is the process that launches codex. The cell's own yaml sits in the
    cell's HOME where the cell can edit it, so it may not set the policy when
    the flag is given or under a hand-off. This records who chose the
    posture; it does not sandbox a cell that starts codex itself.
    """
    if policy is not None and policy not in _CODEX_APPROVAL_VALUES:
        raise CellError("--approval-policy must be on-request or never.")
    if policy is None and not handoff:
        return
    if "approval_policy" in cell.extra:
        raise CellError(
            "cell.yaml: an os_user cell's approval_policy is set in the "
            "caller's cell.yaml (commander/lab), not in the cell's own."
        )
    if policy is not None:
        cell.extra["approval_policy"] = policy


def _spawn_env_base(cell: Cell) -> dict[str, str]:
    """The scrub, the spawn marker, and >>> THE CELL'S OWN IDENTITY <<<.

    #360. Identity used to fail TOWARD ``lab-ovh`` rather than closed, through
    three independent defaults each masking the others. The root was one layer
    above all three: THE LAUNCHER KNEW EXACTLY WHICH CELL IT WAS CREATING AND
    NEVER SAID SO, so every cell had to INFER itself from a config file keyed on
    cwd — and cwd is not a cell identifier. Two Claude-family cells on this box
    (lab-ovh and meta-muse) run with cwd=$HOME, where the "project" settings file
    IS the user settings file, so no per-project override can tell them apart.
    A field at the point of creation is the only fix that reaches them.

    >>> ``cell`` IS REQUIRED, AND THAT IS THE WHOLE MECHANISM. <<< A rule
    repeated at N call sites is a rule applied at N-1; this was already true here
    (four env builders, four hand-copied ``SWARPH_SPAWN`` lines, and only grok's
    took the cell). A stamp that a future provider's env builder COULD forget is
    a stamp that a future provider WILL forget. Taking the cell positionally
    means the omission does not compile, rather than merely being wrong.

    MEASURED, and it constrains deployment: Claude Code's ``settings.json`` env
    OVERRIDES the inherited process env (probe, 2026-08-11 — parent said
    FROM-PARENT-ENV, settings said FROM-SETTINGS, the hook observed
    FROM-SETTINGS). So this stamp is INERT until ``env.SWARPH_SELF`` is removed
    from ~/.claude/settings.json. The stamp and that removal are ATOMIC, not
    sequential — shipping either alone changes nothing or fails cells closed.
    """
    env = scrub_env_for_subprocess()
    env["SWARPH_SPAWN"] = "1"
    env["SWARPH_SELF"] = cell.name
    mode, _source = _resolve_channel(cell)
    # NOTE: the marketplace/validity gate lives in _validate_channel, which
    # _build_claude_argv (and the muse env builder) run. This base stays a
    # pure reflection of the resolved mode so every provider's env agrees.
    # #1022: SWARPH_CHANNEL must be exported too, whatever the mode's source.
    # channel_opted_in() (channel.py) gates on SWARPH_CHANNEL alone, so a
    # mode that came from cell.yaml — not from the parent env — left the
    # session with SWARPH_CHANNEL_CELL set and the channel deaf: the server
    # never declared claude/channel (droplet 4 days, gridiron on lab).
    if mode in {"allowlisted", "dev"}:
        env["SWARPH_CHANNEL"] = mode
        env["SWARPH_CHANNEL_CELL"] = cell.name
    else:
        env.pop("SWARPH_CHANNEL", None)
        env.pop("SWARPH_CHANNEL_CELL", None)
    return env


def _claude_env(cell: Cell) -> dict[str, str]:
    """Subscription-billing env for an interactive ``claude`` session.

    The canonical billing-redirect scrub plus the SWARPH_SPAWN marker. Without
    this an ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_AUTH_TOKEN`` set in the parent
    env (an identity proxy / metered relay) would be inherited by the spawned
    ``claude`` and silently flip it off subscription auth to a metered endpoint
    while still reporting ``cost_usd`` 0.0 — the adversarial-sweep CRIT.
    """
    env = _spawn_env_base(cell)
    # Disable the Claude Code in-session rating survey ("How is Claude doing this
    # session?"). On a headless/automated cell it pops up as a modal that the
    # wake-injector refuses to type into, so it stalls scheduled wakes
    # indefinitely (a survey deferred the weekly newsletter 2+ hours — see
    # feedback_modal_stalls_cell_wake). Suppresses ONLY the survey; does NOT
    # touch telemetry / auto-update / error reporting.
    env["CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY"] = "1"
    return env


def _muse_env(cell: Cell) -> dict[str, str]:
    """Launch env for an interactive ``muse`` session.

    Claude billing scrub + identity stamp (shared), plus the external-agent
    ingress gate when the cell takes the `ingress` channel. The gate must be
    in the environment AT SESSION LAUNCH — it cannot be enabled mid-session
    (measured on card #961: list/send without it reads "external agent
    ingress is unavailable"). `_validate_channel` already ran at the
    run_spawn choke point; the mode read here agrees with it by construction.
    """
    env = _claude_env(cell)
    mode, _source = _resolve_channel(cell)
    if mode == "ingress":
        env["MUSE_EXPERIMENTAL_EXTERNAL_AGENT_INGRESS"] = "on"
    return env


def _agy_env(cell: Cell) -> dict[str, str]:
    """Subscription-billing env for an ``agy`` (antigravity/Gemini) session.

    Delegates to the shared scrub, which strips the full billing-redirect class
    (GEMINI_API_KEY / GOOGLE_API_KEY / GEMINI_BASE_URL / GOOGLE_APPLICATION_
    CREDENTIALS / GOOGLE_CLOUD_PROJECT / VERTEX_*) — a superset of the four GCP
    keys this previously popped by hand.
    """
    env = _spawn_env_base(cell)
    return env


def _build_agy_argv(
    cell: Cell, no_starter: bool, passthrough: list[str]
) -> list[str]:
    argv = ["agy"]

    # Resume THIS cwd's conversation. agy keys sessions internally by the full
    # workspace path and starts FRESH gracefully when there's none (gemini-researcher
    # verified live 2026-07-01), so --continue is unconditional — no guard, and NOT
    # keyed on ~/.gemini/history/ (a retired gemini-cli path antigravity never writes).
    argv.append("--continue")

    # codex is adding cell.sandbox; default ON, only off on explicit falsy
    sandbox_attr = getattr(cell, "sandbox", None)
    if sandbox_attr is not None:
        is_sandbox = sandbox_attr
    else:
        is_sandbox = cell.extra.get("sandbox", True)
        
    if is_sandbox is not False:
        argv.append("--sandbox")
    
    # `.` NOT the absolute path (#314), same reasoning as codex's `-C .`:
    # AntigravityMembrane.launch now chdirs to cell.cwd first, so `.` resolves
    # identically — but an absolute Windows path containing spaces gets re-split
    # crossing the exec boundary and produces an unexpected-argument error. The
    # directory is still declared; only its SPELLING changes.
    argv.extend(["--add-dir", "."])
    
    if not no_starter and cell.starter_prompt_path:
        starter = read_starter_prompt(cell)
        if starter:  # skip an empty starter file (matches claude/grok membranes)
            argv.extend(["--prompt-interactive", starter])

    argv.extend(passthrough)
    return argv


def _newest_codex_session_for_cwd(cwd, sessions_root=None, *, pinned=None):
    """Newest codex session_id recorded for this cwd (interactive, not codex_exec), or None.
    Codex `--last` is global; swarph does the per-cwd selection. Never raises."""
    import glob
    root = Path(sessions_root) if sessions_root else (Path.home() / ".codex" / "sessions")
    try:
        files = sorted(glob.glob(str(root / "**" / "rollout-*.jsonl"), recursive=True))
    except OSError:
        return None
    # codex records os.getcwd() (realpath-resolved) while cell.cwd may be a logical
    # path — accept either so a symlinked cwd still matches (never a false fresh).
    try:
        targets = {str(cwd), str(Path(cwd).resolve())}
    except OSError:
        targets = {str(cwd)}
    # sorted() is ascending (zero-padded YYYY/MM/DD + ISO-ts in the path), so walk
    # from the NEWEST end and return the first cwd match — no need to read older
    # files. isinstance guards keep "never raises" airtight for a non-dict first line.
    for f in reversed(files):
        try:
            with open(f) as fh:
                meta = json.loads(fh.readline())
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        pl = meta.get("payload", meta)
        if not isinstance(pl, dict):
            continue
        if pl.get("cwd") in targets and pl.get("originator") != "codex_exec":
            sid = pl.get("session_id") or pl.get("id")
            if sid and (pinned is None or sid == pinned):
                return sid
    return None


#: muse keeps a workspace-keyed session index. Read-only, and consulted ONLY to
#: decide whether `resume` is safe — never written.
_MUSE_SESSION_INDEX = "~/.local/share/muse/session-index.db"


def _muse_has_session_for(cwd: Path) -> bool:
    """Has muse recorded a session for THIS workspace?

    >>> WHY THIS EXISTS AT ALL: `muse resume` WITH NO ARGUMENT OPENS AN
    INTERACTIVE PICKER. <<< On a spawned cell there is nobody to pick, so it
    would hang the session forever — the failure mode is a silent stall, not an
    error. `--last` avoids the picker but FAILS when the workspace has no prior
    session. So the membrane must know which case it is in before it builds argv.

    Answered from muse's OWN index (``sessions.workspace_root``) rather than by
    scanning session files: the index is the thing muse itself resolves
    "most recent session in this workspace" against, so this asks the same
    question the CLI will.

    ONLY RETAINED SESSIONS COUNT (``prompt_count > 0``). muse writes an index
    row when a session is CREATED, prompts or none, but `--last` resolves over
    sessions it RETAINED — and a zero-prompt stub is not one. Existence-only
    counting bricked meta-muse after the #1940 cutover moved its cwd
    (2026-12-08): the new workspace held only a stub, this said "resume",
    and muse exited 1 with "no retained sessions found for this workspace"
    on every spawn. A stub must read as "no session": the cell starts fresh,
    and its first prompt makes that session retained for the next spawn.
    (The pinned-UUID path keeps existence-only semantics — muse DOES resume
    a stub by explicit UUID; verified by hand 2026-12-08.)

    FAILS TOWARD "NO SESSION", DELIBERATELY. A missing, locked, or
    schema-changed index yields False, and the cell starts FRESH. Getting that
    wrong costs continuity; getting it wrong in the other direction costs a hung
    pane that looks alive. Losing a resume is recoverable; a stalled cell is the
    deafness class this fleet keeps paying for.

    There is deliberately NO ``is_file()`` pre-check: the guarded
    ``mode=ro`` open below is the single probe, and a missing index fails
    there into the same ``False``. A pre-check stat can itself raise
    (``PermissionError`` from an untraversable parent directory), which
    would escape as a traceback instead of resolving toward "no session".
    """
    try:
        import sqlite3
        db = Path(os.path.expanduser(_MUSE_SESSION_INDEX))
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            row = con.execute(
                "SELECT 1 FROM sessions WHERE workspace_root = ?"
                " AND prompt_count > 0 LIMIT 1",
                (str(cwd),),
            ).fetchone()
        finally:
            con.close()
        return row is not None
    except Exception:
        # sqlite3 raises a family of errors (locked, corrupt, missing table).
        # None of them mean "resume is safe", and all of them mean the same
        # thing to the caller.
        return False


def _muse_session_exists(session_id: str) -> bool:
    """Is this UUID present in muse's own session index?

    The pinned counterpart to :func:`_muse_has_session_for`: that one asks
    "any session for THIS WORKSPACE" (drives ``--last`` vs fresh); this one
    asks "THIS EXACT UUID" (drives pinned-``resume <uuid>`` vs REFUSE).

    Same read-only discipline (``mode=ro`` URI, never written) and same
    failure direction reasoning — except the direction FLIPS. Here a
    missing, locked, or schema-changed index yields False, and the caller
    REFUSES rather than falling back: ``--last`` would resume the wrong
    conversation and a fresh start would silently drop the pin, and both
    look like a working spawn. Cannot-evaluate must resolve toward the
    loud failure, not the recoverable one.

    There is deliberately NO ``is_file()`` pre-check: the guarded
    ``mode=ro`` open below is the single probe, and a missing index fails
    there into the same ``False`` (and therefore the same refusal). A
    pre-check stat can itself raise (``PermissionError`` from an
    untraversable parent directory), which would escape as a traceback
    instead of the designed one-line refusal.
    """
    try:
        import sqlite3
        db = Path(os.path.expanduser(_MUSE_SESSION_INDEX))
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            row = con.execute(
                "SELECT 1 FROM sessions WHERE session_id = ? LIMIT 1",
                (session_id,),
            ).fetchone()
        finally:
            con.close()
        return row is not None
    except Exception:
        # sqlite3 raises a family of errors (locked, corrupt, missing table).
        # None of them mean "the pinned session is safe to resume", and all
        # of them mean the same thing to the caller: refuse.
        return False


def _build_muse_argv(cell: Cell, no_starter: bool, passthrough: list[str]) -> list[str]:
    """muse's argv. ITS GRAMMAR IS NOT CLAUDE'S, WHICH IS WHY THIS EXISTS.

    MuseMembrane previously subclassed ClaudeMembrane with only ``name = "muse"``
    and therefore launched the ``claude`` binary — the membrane was a LABEL, and
    `swarph spawn` on a muse cell started Claude Code wearing muse's mesh
    identity. The live cell was running ``muse-bin`` started by hand.

    The grammars differ structurally, not cosmetically:
      * claude PINS a session UUID at creation (``--session-id``); MUSE HAS NO
        SUCH FLAG. It resumes via ``resume --last`` / ``<uuid>`` / a picker, so
        muse belongs on codex's resume-by-discovery pattern, not claude's.
      * ``resume`` is a SUBCOMMAND, not a flag, and must precede its options.

    APPROVAL STAYS ON. ``--yolo`` / ``--disable-approval`` are still the
    operator's to pass through, never a library default.

    THE SANDBOX IS THE EXCEPTION, AND IT IS NOT A POSTURE CHOICE. muse's OS
    sandbox is broken: a cell launched with it enabled does not become a
    working cell. ``--disable-sandbox`` is therefore unconditional on both the
    fresh and resume paths (it is a root option and may sit on either side of
    ``resume`` — pinned immediately after ``muse`` so the two paths cannot
    drift). This is a known-broken-default workaround, not a silent
    ``--yolo``. When the sandbox works, delete the flag and the test that
    pins it; do not "complete the pattern" by weakening approval to match.
    """
    pinned = getattr(cell, "session_id", None)
    if pinned:
        # >>> CELL.YAML-PINNED UUID (card #1956). <<< Replaces ONLY "--last"
        # with the pinned uuid: every other argument, root option, and the
        # approval posture stays exactly as the --last resume path. The pin
        # must exist in muse's OWN index first — a missing or unreadable
        # index is indistinguishable from "no such session", so both REFUSE
        # (CellError, surfaced by run_spawn as a spawn refusal). NEVER fall
        # back to --last or a fresh session here: either would silently run
        # the wrong conversation while looking like a working pinned resume.
        if not _muse_session_exists(pinned):
            raise CellError(
                f"cell.yaml: pinned session_id {pinned!r} was not found in "
                f"the muse session index ({_MUSE_SESSION_INDEX}) — the "
                "index is missing, unreadable, or holds no such session. "
                "Refusing to resume a different session or start a fresh "
                "one: fix the pinned UUID, or remove session_id from "
                "cell.yaml for discovery-based resume."
            )
        return ["muse", "--disable-sandbox", "resume", pinned, *passthrough]

    if _muse_has_session_for(cell.cwd):
        # >>> RESUME HAS NO PROMPT SLOT, AND THAT IS A REAL LIMITATION, NOT AN
        # OVERSIGHT. <<< `muse resume` accepts only --last / <uuid>; there is
        # nowhere to put the starter. claude appends it on BOTH branches via
        # --append-system-prompt, so muse's assisted-memory starter reaches a
        # FRESH session only. Recorded here rather than left to be discovered:
        # a resumed muse cell keeps its own continuity but does NOT receive the
        # restored-task text. `muse session-message` may be the eventual answer;
        # it is a separate integration, not a silent workaround.
        return ["muse", "--disable-sandbox", "resume", "--last", *passthrough]

    argv = ["muse", "--disable-sandbox"]
    if not no_starter:
        starter = read_starter_prompt(cell)
        if starter:
            # muse takes the prompt POSITIONALLY (`muse [OPTIONS] [PROMPT]`).
            # It has no --append-system-prompt; using claude's flag here would
            # be rejected by the CLI, and using none would silently drop the
            # assisted-memory restore that a muse cell already depends on.
            argv.append(starter)
    argv.extend(passthrough)
    return argv


def _codex_resume_id(cell: Cell) -> Optional[str]:
    if cell.session_id:
        sid = _newest_codex_session_for_cwd(cell.cwd, pinned=cell.session_id)
        if not sid:
            raise CellError(f"missing pinned Codex rollout {cell.session_id} for {cell.cwd}")
        return sid
    return _newest_codex_session_for_cwd(cell.cwd)


def _build_codex_argv(cell: Cell, passthrough: list[str]) -> list[str]:
    sid = _codex_resume_id(cell)
    if sid:
        argv = ["codex", "resume", sid]
    else:
        argv = ["codex"]
    argv.extend([
        # `.` NOT the absolute path (#314). CodexMembrane.launch chdirs to cell.cwd
        # first, so `.` resolves identically — but an absolute Windows path with
        # spaces gets re-split crossing the exec boundary, and `.` cannot. The
        # workspace root stays explicitly declared; only its SPELLING changes.
        "-C",
        ".",
        "-s",
        _codex_sandbox(cell),
        "-a",
        _codex_approval(cell),
    ])
    if "model" in cell.extra:
        argv.extend(["-m", cell.extra["model"]])
    if "approvals_reviewer" in cell.extra:
        reviewer = cell.extra["approvals_reviewer"]
        if reviewer not in ("auto_review", "user"):
            raise CellError("cell.yaml: approvals_reviewer must be auto_review or user.")
        argv.extend(["-c", f'approvals_reviewer="{reviewer}"'])
    if "codex_profile" in cell.extra:
        profile = cell.extra["codex_profile"]
        if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", profile):
            raise CellError(
                "cell.yaml: codex_profile must be a plain identifier "
                "(ASCII letters, digits, underscores and hyphens; no leading hyphen)."
            )
        argv.extend(["--profile", profile])
    argv.extend(passthrough)
    return argv


def _scrubbed_codex_env(cell: Cell) -> dict[str, str]:
    """Subscription-billing env for a ``codex`` (GPT) session.

    The shared billing-redirect scrub plus the codex-specific org-scoping keys
    (see ``_CODEX_EXTRA_LEAK_KEYS``) that the shared denylist does not cover.
    """
    env = _spawn_env_base(cell)
    for key in _CODEX_EXTRA_LEAK_KEYS:
        env.pop(key, None)
    return env


#: grok cell isolated-HOME subdir, created/used INSIDE the cell cwd so the
#: cell's grok sessions + memory + auth.json symlink never mix with the
#: operator's personal ``~/.grok`` (cell.yaml: "Separate HOME (~/.grok-cell
#: inside cwd)").
_GROK_CELL_HOME_SUBDIR = ".grok-cell"

#: Vibe cell HOME. GROUNDED against real vibe 2.23.3 on 2026-08-05:
#: `HOME=<tmp> vibe --check-upgrade` CREATES `<tmp>/.vibe`, so vibe honours
#: $HOME and an isolated HOME genuinely separates the cell's state from the
#: operator's. That probe matters: `--version` does NOT touch state, so it
#: proves nothing, and the decisive test would otherwise be a real prompt —
#: an auth-touching action this repo does not probe.
#: Operator state observed at ~/.vibe: .env (0600, the credential),
#: config.toml (0600), vibehistory (the durable conversation log),
#: trusted_folders.toml, cache.toml, logs/session/.
_VIBE_CELL_HOME_SUBDIR = ".vibe-cell"

#: Grok cell env: DENY-BY-DEFAULT for the grok/xai namespace. A cell has its own
#: ISOLATED HOME + file-based config, so it must inherit NOTHING grok-specific
#: from the operator's interactive env — every ``GROK_*``/``XAI_*`` var is a
#: potential redirect: ``GROK_HOME``/``GROK_AUTH_PATH``/``GROK_AUTH`` override the
#: isolated HOME and auth path ENTIRELY (so an inherited one silently bypasses
#: the whole isolation scheme — grok honors GROK_HOME over $HOME);
#: ``GROK_AUTH_PROVIDER_COMMAND`` runs an arbitrary auth command;
#: ``GROK_MANAGED_CONFIG_URL`` + the ``GROK_OAUTH2_*`` / ``*_URL`` family redirect
#: endpoints. Enumerating them is whack-a-mole, so scrub the whole namespace and
#: let grok fall back to its built-in xAI $0 defaults + the symlinked auth.json.
#: Allowlist only a var the cell genuinely needs to RECEIVE from the parent —
#: none today.
_GROK_ENV_ALLOWLIST: frozenset = frozenset()


def _scrub_grok_namespace(env: dict) -> None:
    for key in [
        k for k in env
        if (k.startswith("GROK_") or k.startswith("XAI_"))
        and k not in _GROK_ENV_ALLOWLIST
    ]:
        env.pop(key, None)


#: Default grok sandbox profile. Built-in profiles: off, workspace, devbox,
#: read-only, strict. ``workspace`` confines filesystem writes to the cwd while
#: keeping network (mesh) reachable — empirically Landlock restrict_network=false
#: for workspace (strict/read-only request restrict_network=true, which blocks
#: child network on kernels with Landlock V4+/full seccomp TCP filtering; on
#: older kernels the seccomp-fallback localhost rules still let the mesh through).
#: Override via top-level ``sandbox`` in cell.yaml (``sandbox: off`` disables).
_GROK_DEFAULT_SANDBOX = "workspace"


def _grok_env(cell: Cell) -> dict[str, str]:
    """Subscription/OIDC env for a local ``grok`` CELL session ($0 path).

    On top of the canonical billing scrub:
      * DENY-BY-DEFAULT scrub of the whole ``GROK_*``/``XAI_*`` namespace (see
        ``_scrub_grok_namespace``) — closes the redirect class incl
        ``GROK_HOME``/``GROK_AUTH_PATH`` (which would bypass the isolated HOME)
        and ``GROK_AUTH_PROVIDER_COMMAND``; grok falls back to its built-in xAI
        $0 defaults + the symlinked auth.json.
      * HOME → an ISOLATED dir inside the cell cwd, with the operator's
        ``~/.grok/auth.json`` symlinked to ``<HOME>/.grok/auth.json`` (grok reads
        auth at ``$HOME/.grok/auth.json`` — strace-verified; the link MUST be in
        the ``.grok`` subdir, not at ``$HOME/auth.json``), so the cell's
        sessions/memory/auth never mix with the operator's personal ``~/.grok``.
      * SWARPH_SPAWN marker — the tmux re-entry loop-guard (see
        ``_launch_via_tmux``) and the install-hook double-inject guard.

    MESH_GATEWAY_TOKEN is deliberately NOT popped — same as the claude/codex/agy
    membranes, the cell inherits the gateway token so its mesh DMs work out of
    the box. (A per-peer-token cutover is a separate, explicit feature: it
    requires placing the per-peer token file in the cell HOME, which this
    membrane does not do, so popping the shared token here would silently mute
    the cell on the mesh.)
    """
    env = _spawn_env_base(cell)
    _scrub_grok_namespace(env)

    cell_home = cell.cwd / _GROK_CELL_HOME_SUBDIR
    grok_dir = cell_home / ".grok"
    grok_dir.mkdir(parents=True, exist_ok=True)
    _link_grok_auth(grok_dir / "auth.json")
    env["HOME"] = str(cell_home)
    env["PYTHONUSERBASE"] = site.getuserbase()
    return env


def _git_identity_env(cell: Cell) -> dict[str, str]:
    """Per-cell git author/committer identity for the spawned session.

    So a cell's commits are attributable to IT — the RACI ownership reconcile key
    — instead of folding into a shared global ``git config user.name`` (which is
    why co-located cells were previously indistinguishable in git history). Every
    membrane merges this into the child env before exec, so it works uniformly
    across claude/codex/antigravity/grok.

    Identity resolution:
      * default ``GIT_AUTHOR_NAME`` = the cell's MESH name (``cell.name`` — e.g.
        ``lab-ovh``/``science-claude``, NOT the spawn ``role``), email
        ``<name>@brainsurfing.tech``;
      * an optional ``git_identity: {name, email}`` block in the cell.yaml (carried
        through ``cell.extra``, so no schema change) overrides either field.

    The cell identity intentionally WINS over any inherited ``GIT_AUTHOR_*`` (the
    cell is the author), so the membranes ``.update()`` the env with this last.
    """
    name = cell.name
    email = f"{cell.name}@brainsurfing.tech"
    extra = getattr(cell, "extra", None)
    if isinstance(extra, dict):
        gid = extra.get("git_identity")
        if isinstance(gid, dict):
            if gid.get("name"):
                name = str(gid["name"])
            if gid.get("email"):
                email = str(gid["email"])
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }


def _link_grok_auth(link: Path) -> None:
    """Symlink the operator's ``~/.grok/auth.json`` to ``link`` for $0 OIDC.

    Robust + idempotent: skips when ``link`` already resolves to the operator
    auth; replaces a STALE/foreign/dangling link (validated via ``is_symlink`` +
    ``readlink``, which a dangling link's ``exists()`` reports False for);
    never clobbers a real file; never crashes the spawn (best-effort — grok
    falls back to its own auth flow on any failure).
    """
    op_auth = Path.home() / ".grok" / "auth.json"
    if not op_auth.exists():
        return
    try:
        if link.is_symlink():
            if link.readlink() == op_auth:
                return  # already correct
            link.unlink()  # stale/foreign/dangling link → replace
        elif link.exists():
            return  # a real file is present — do not clobber
        link.symlink_to(op_auth)
    except OSError:
        pass


def _grok_session_exists(cell: Cell) -> bool:
    """True if grok already has a session for this cell's (HOME, cwd).

    grok keys sessions by url-encoded cwd under
    ``$HOME/.grok/sessions/<quote(cwd)>/<uuid>/``. Used to decide genesis vs
    continue: grok's ``--resume`` REQUIRES a pre-existing session (unlike claude
    ``--session-id`` which MINTS one), so passing a swarph-minted UUID on genesis
    errors "Session does not exist". Detecting a prior session lets us pass
    ``--continue`` (resume most-recent for cwd) only when it's safe.
    """
    enc = quote(str(cell.cwd), safe="")
    sdir = cell.cwd / _GROK_CELL_HOME_SUBDIR / ".grok" / "sessions" / enc
    try:
        return sdir.is_dir() and any(p.is_dir() for p in sdir.iterdir())
    except OSError:
        return False


def _build_grok_argv(
    cell: Cell,
    no_starter: bool,
    passthrough: list[str],
) -> list[str]:
    """Build the ``grok`` cell argv. Grounded against real grok 0.2.54.

    - ``--cwd <cwd>`` keys grok's cwd-scoped session + memory to the cell dir.
    - ``--continue`` (resume most-recent session for the cwd) ONLY when a prior
      grok session exists. grok mints + owns its own session UUIDs and
      ``--resume`` REQUIRES an existing one, so on genesis we pass NO session
      flag and let grok mint (a swarph-minted UUID would error "Session does not
      exist"). grok's own durable cross-session memory carries identity either
      way.
    - ``--system-prompt-override <starter>`` carries the cell's swarph starter /
      identity when one is configured (the real flag; NOT ``--agent``, which is
      grok's agent-PROFILE selector — an unknown swarph role name is silently
      ignored, giving the cell no identity).
    - ``--sandbox <profile>`` confines the cell (default ``workspace``); the
      ONLY sibling that is both auto-approve AND unconfined is a security
      escalation, and ``--sandbox`` is an independent axis from approval. Set
      top-level ``sandbox: off`` in cell.yaml to disable.
    - ``--always-approve`` (default on) is the unattended-cell autonomy posture;
      opt out via top-level ``always_approve: false`` in cell.yaml.
    """
    argv = ["grok", "--cwd", str(cell.cwd)]

    if _grok_session_exists(cell):
        argv.append("--continue")

    if not no_starter and cell.starter_prompt_path:
        starter = read_starter_prompt(cell)
        if starter:
            argv.extend(["--system-prompt-override", starter])

    # cell.sandbox is the canonical field (codex uses it too); grok built-in
    # profiles are off/workspace/devbox/read-only/strict. Default workspace
    # (keeps mesh network; strict/read-only restrict it on Landlock V4+ kernels).
    sandbox = getattr(cell, "sandbox", None)
    if sandbox is None:
        sandbox = _GROK_DEFAULT_SANDBOX
    if sandbox and str(sandbox).lower() not in ("off", "false", "none"):
        argv.extend(["--sandbox", str(sandbox)])

    if cell.extra.get("always_approve", True) is not False:
        argv.append("--always-approve")

    argv.extend(passthrough)
    return argv


def _print_banner() -> None:
    sys.stderr.write(_BANNER.format(version=__version__))
    sys.stderr.flush()


def _print_dry_run(
    cell: Cell,
    session_id: Optional[str],
    was_generated: bool,
    argv: list[str],
    new_instance: bool = False,
    effective_role: Optional[str] = None,
) -> None:
    is_sibling = (
        new_instance
        and effective_role is not None
        and effective_role != cell.role
    )
    if is_sibling:
        sid_label = f"minted (sibling slot {effective_role!r}, persisted)"
    elif was_generated:
        sid_label = "minted+persisted"
    else:
        sid_label = "reused"
    print(f"# swarph spawn dry-run", file=sys.stderr)
    print(f"#   cell:        {cell.source_path}", file=sys.stderr)
    print(f"#   schema:      {cell.schema_version}", file=sys.stderr)
    print(f"#   name:        {cell.name}", file=sys.stderr)
    print(f"#   role:        {cell.role}", file=sys.stderr)
    print(f"#   cwd:         {cell.cwd}", file=sys.stderr)
    # #314: codex/antigravity argv now carry `.` rather than the absolute cwd, so
    # the STDOUT line stopped being a self-sufficient command — pasted into a shell
    # somewhere else it silently targets the WRONG directory instead of failing.
    # The cwd is printed above, but on STDERR, and `--dry-run | sh` keeps only
    # stdout. Say the precondition on the same stream as the header that carries it.
    if any(a == "." for a in argv):
        print(f"#   NOTE:        argv paths are RELATIVE — run this from the cwd above",
              file=sys.stderr)
    if cell.provider == "codex":
        print(f"#   session_id:  {session_id or _CODEX_PRINT_ID_NOTE}", file=sys.stderr)
    else:
        print(
            f"#   session_id:  {session_id} ({sid_label})",
            file=sys.stderr,
        )
    if cell.provider == "codex":
        print(
            "#   starter:     cwd AGENTS.md auto-read by codex; no "
            "--append-system-prompt injection",
            file=sys.stderr,
        )
    else:
        print(
            f"#   starter:     "
            f"{cell.starter_prompt_path or '(none)'}",
            file=sys.stderr,
        )
    print(f"#   provider:    {cell.provider}", file=sys.stderr)
    channel_cell = _spawn_env_base(cell).get("SWARPH_CHANNEL_CELL")
    if channel_cell:
        print(
            f"#   channel:     plugin:swarph@swarph, SWARPH_CHANNEL_CELL={channel_cell}",
            file=sys.stderr,
        )
    if cell.lineage is not None:
        print(
            f"#   lineage:     parent_peer_id="
            f"{cell.lineage.parent_peer_id!r} "
            f"signature={cell.lineage.spawn_manifest_signature!r}",
            file=sys.stderr,
        )
    # Redact the (potentially long) starter prompt from the printed
    # command so the dry-run output stays scannable.
    redacted = []
    skip_next = False
    for tok in argv:
        if skip_next:
            redacted.append(f"<{len(tok)}-char starter prompt>")
            skip_next = False
            continue
        if tok == "--append-system-prompt":
            skip_next = True
        redacted.append(tok)
    print(" ".join(redacted))


def _console_is_genuine_wt() -> bool:
    """True ONLY if the controlling terminal is positively a real Windows Terminal.

    Confirms a genuine Windows Terminal by walking the parent-process chain (via the
    Win32 toolhelp snapshot API) and checking whether any ancestor process executable
    is ``WindowsTerminal.exe`` (case-insensitive). This is GROUND TRUTH, unlike the
    ``WT_SESSION`` environment variable — which is inherited into child ``conhost``
    consoles on corporate setups, and is set whenever a shell is launched from WT at
    all, so it cannot distinguish "this console is a real WT" from "an ancestor once
    was, but I'm now in a broken conhost".

    Returns False on any non-win32 platform (the whole relaunch is win32-gated). The
    ENTIRE Win32 body is wrapped in ``try/except Exception: return False`` so any
    error — missing API, weird process state, access denied — fails SAFE toward
    "not confirmed", which makes the caller RELAUNCH (the foolproof direction).

    This helper is the ONLY piece that touches ctypes/Win32 and cannot be exercised
    on a non-Windows box; the decision logic around it is fully unit-tested via mocks.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        MAX_PATH = 260

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_char * MAX_PATH),
            ]

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        if not snapshot or snapshot == INVALID_HANDLE_VALUE:
            return False
        try:
            # Build {pid: (ppid, exe_name_lower)} for every live process.
            procs: dict[int, tuple[int, str]] = {}
            entry = PROCESSENTRY32()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
            ok = kernel32.Process32First(snapshot, ctypes.byref(entry))
            while ok:
                try:
                    exe = entry.szExeFile.decode("utf-8", "replace").lower()
                except Exception:
                    exe = ""
                procs[int(entry.th32ProcessID)] = (
                    int(entry.th32ParentProcessID),
                    exe,
                )
                ok = kernel32.Process32Next(snapshot, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot)

        # Walk from our own pid up through ppids; bounded + cycle-guarded.
        pid = os.getpid()
        seen: set[int] = set()
        for _ in range(12):
            if pid in seen or pid == 0:
                break
            seen.add(pid)
            info = procs.get(pid)
            if info is None:
                break
            ppid, _exe = info
            parent = procs.get(ppid)
            if parent is not None and parent[1] == "windowsterminal.exe":
                return True
            pid = ppid
        return False
    except Exception:
        return False


def _relaunch_in_windows_terminal(
    binary: str, argv: list[str], cwd: Path,
    env_factory: Callable[[], dict[str, str]],
) -> bool:
    """Auto-fix the conhost TUI bug by relaunching the session in Windows Terminal.

    PROVIDER-GENERIC since the base-hoist. The parameters were named ``claude_bin``
    / ``claude_argv`` while ClaudeMembrane was the only caller; nothing about the
    body was claude-specific, and the names were the only thing saying otherwise.

    On legacy Windows console (``conhost.exe``), a full-screen TUI breaks on input.
    The measured instances differ per provider and BOTH are real:
      * claude (Ink/node): the SGR terminator ``m`` leaks from the output stream
        into stdin, so Enter inserts a literal ``m`` instead of submitting
        (docs/WINDOWS_KNOWN_ISSUES.md);
      * codex (Rust/ratatui): Enter EXITS the CLI at a prompt, and output from the
        parent shell interleaves with the TUI's redraw, eating characters
        (measured on workstation-lc 2026-08-05, board #314).
    Windows Terminal handles VT-input correctly. The DEFAULT is to relaunch (rescue):
    unless we can POSITIVELY confirm we're already in a genuine Windows Terminal, we
    pop a fresh WT window and return True (the caller should exit this console).

    >>> DO NOT re-narrow this to one provider. It was claude-only for months purely
    because the CALL SITE lived in ClaudeMembrane, and the two cells the commander
    had to launch by hand all that time were exactly the two that never got it. <<<

    Genuine-WT detection is via process ancestry (``_console_is_genuine_wt``), NOT the
    inheritable ``WT_SESSION`` env var — which wrongly looked like "already in good WT"
    on corporate conhosts and on any shell launched from WT, leaving users stuck on a
    broken console with no new window (live repro 2026-06-03 on workstation-lc).

    Two env overrides:
      * ``SWARPH_FORCE_WT=1`` — ALWAYS relaunch, even from a genuine Windows Terminal;
      * ``SWARPH_WIN_ACK=1``  — NEVER relaunch (explicit "run here anyway" opt-out).

    No-op (returns False) when:
      * not Windows;
      * stdout is not an interactive TTY (CI / piped / redirected) — there is no
        human console to relaunch from, and a detached WT window would be wrong;
      * we are inside a tmux pane (``$TMUX`` set) — tmux provides its own PTY with
        correct VT-input handling, so the Ink TUI works there exactly as in Windows
        Terminal; rescuing into a fresh WT window would ESCAPE the pane (the cell
        would detach from the supervised session). This guard is what lets a cell
        born in ``_launch_via_tmux`` exec claude in place instead of bouncing to WT;
      * we are already inside a session WE spawned (``SWARPH_SPAWN`` set) — the
        reliable loop-guard: a relaunched session can never re-relaunch;
      * operator opted to stay put (``SWARPH_WIN_ACK=1``);
      * we positively confirm a genuine Windows Terminal via ancestry AND not
        force-requested — the TUI works there, no redundant window;
      * ``wt.exe`` is not installed (e.g. locked-down corporate box) — caller warns.
    """
    if sys.platform != "win32":
        return False
    if not sys.stdout.isatty():
        return False
    if os.environ.get("TMUX"):
        return False
    if os.environ.get("SWARPH_SPAWN"):
        return False
    if os.environ.get("SWARPH_WIN_ACK"):
        return False
    # Skip the relaunch ONLY when we can positively confirm we're already in a
    # genuine Windows Terminal (TUI works there) — verified by process ancestry,
    # NOT the inheritable WT_SESSION env var. Default is to relaunch (rescue):
    # if we can't confirm a good WT, we pop a fresh one. SWARPH_FORCE_WT forces
    # relaunch even from a genuine WT.
    if not os.environ.get("SWARPH_FORCE_WT") and _console_is_genuine_wt():
        return False
    wt = shutil.which("wt")
    if not wt:
        return False
    # Relaunch claude inside Windows Terminal, in the cell's cwd, carrying
    # SWARPH_SPAWN=1 so a SessionStart hook doesn't double-inject the starter.
    # argv[0] is the provider's argv0 (e.g. "claude"/"codex"); the real flags are
    # argv[1:]. The resolved BINARY path replaces argv0 because wt needs an
    # executable, not a bare name. (Renamed from claude_bin/claude_argv with the
    # #314 hoist — the body kept the old names and NameError'd until four existing
    # tests caught it. A rename that stops at the signature is not a rename.)
    wt_cmd = [wt, "-d", str(cwd), "--", binary, *argv[1:]]
    # LAZY ON PURPOSE: some providers' env builders have SIDE EFFECTS
    # (grok and vibe create the cell-home tree and link auth). Building
    # eagerly at the call site would fire them on every spawn, including
    # the paths that never relaunch. The factory is invoked only once the
    # relaunch is committed.
    env = env_factory()
    # >>> THIS PATH USED TO BUILD ``{**os.environ, "SWARPH_SPAWN": "1"}`` AND
    # LAUNCH THE PROVIDER BINARY DIRECTLY WITH IT. <<< Two things rode on
    # that, and neither was visible from the call site:
    #   * THE BILLING-REDIRECT SCRUB WAS BYPASSED. An ANTHROPIC_BASE_URL /
    #     ANTHROPIC_AUTH_TOKEN in the operator env reached the relaunched
    #     cell untouched — the adversarial-sweep CRIT that _claude_env's
    #     docstring says the scrub exists to prevent, alive on the fallback
    #     path. Reachable on Windows whenever tmux/psmux is absent.
    #   * #360's identity stamp never arrived, so the relaunched cell wore
    #     the SPAWNING cell's SWARPH_SELF.
    # The env is now passed IN by the membrane, which is the only layer that
    # knows the provider AND the cell. Found by enumerating launch paths for
    # #360 rather than by reading this function, which had been reviewed.
    try:
        subprocess.Popen(wt_cmd, env=env)
    except OSError as exc:
        print(
            f"swarph spawn: Windows Terminal relaunch failed ({exc}); continuing "
            f"in this console (TUI may misbehave — see docs/WINDOWS_KNOWN_ISSUES.md).",
            file=sys.stderr,
        )
        return False
    print(
        "swarph spawn: relaunched the session in Windows Terminal (avoids the "
        "conhost Enter-inserts-'m' TUI bug). This console can be closed.",
        file=sys.stderr,
    )
    return True


def _tmux_has_session(tmux: str, name: str) -> bool:
    """True if a tmux session named exactly ``name`` already exists.

    Uses the ``=`` exact-match target prefix so a session ``foo`` is not matched
    by a query for ``foobar`` (tmux ``-t`` does prefix/fnmatch resolution without
    it). Any error launching tmux is treated as "no session" — the caller then
    creates one, which is the safe direction.
    """
    try:
        result = proc_limit.call(subprocess.run, 
            [tmux, "has-session", "-t", f"={name}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
         timeout=proc_limit.COMMAND_S, role="command", site="spawn.1529")
    except OSError:
        return False
    return result.returncode == 0


# A Linux username is one argv element: letter or underscore, then letters,
# digits, underscore, or hyphen, optional trailing `$`, at most 32 characters.
# Empty is not a username (the caller treats it as unset). Whitespace, a
# slash, a leading dash, or anything shlex would split is rejected so the
# value can never become a second sudo argument.
_OS_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,31}\$?$")

# Carried on the inner `swarph spawn` argv. An env var would not survive
# `sudo -i`, which resets the environment. A second hand-off is refused.
_OS_USER_HANDOFF = "--os-user-handoff"

# What may cross into the sudo process. Nothing else: not HOME, not a token.
_SUDO_ENV_KEYS = ("PATH", "TERM", "LANG")


def _os_user_reject_reason(raw: object) -> Optional[str]:
    """Why ``raw`` cannot cross sudo as one username, or None if it can.

    ``""`` is not rejected here; the caller treats it as unset.
    """
    if not isinstance(raw, str):
        return "not a string"
    if any(ch.isspace() for ch in raw):
        return "whitespace"
    if "/" in raw:
        return "slash"
    if raw.startswith("-"):
        return "leading dash"
    try:
        parts = shlex.split(raw)
    except ValueError:
        return "not a single argv token"
    if parts != [raw]:
        return "would add an argv element"
    if _OS_USER_RE.fullmatch(raw) is None:
        return "not a username"
    return None


def _foreign_os_user(cell: Cell) -> Optional[str]:
    """Linux user to reach via ``sudo -iu``, or None to stay on today's path.

    The caller is ``os.geteuid()``, compared with ``pwd.getpwnam(os_user).pw_uid``.
    ``LOGNAME`` and ``USER`` are not read. The same uid under another name is
    today's path. An unknown name is refused. Anything that is not one
    username token raises :class:`CellError`.
    """
    extra = getattr(cell, "extra", None)
    if not isinstance(extra, dict) or "os_user" not in extra:
        return None
    raw = extra.get("os_user")
    if raw is None or raw == "":
        return None
    reason = _os_user_reject_reason(raw)
    if reason is not None:
        raise CellError(
            f"os_user is not a single Linux username token ({reason})"
        )
    if pwd is None or not hasattr(os, "geteuid"):
        raise CellError("os_user hand-off requires a POSIX passwd database")
    try:
        record = pwd.getpwnam(raw)
    except KeyError as exc:
        raise CellError(
            f"os_user {raw!r} is not a user on this machine"
        ) from exc
    if record.pw_uid == os.geteuid():
        return None
    return raw


def _single_sudo_token(value: object, what: str) -> str:
    """One argv element safe to place after ``sudo -iu``. Not a shell string."""
    if not isinstance(value, str) or value == "":
        raise CellError(f"{what} is empty; refusing to pass it across sudo")
    if any(ch.isspace() for ch in value) or value.startswith("-") or "/" in value:
        raise CellError(
            f"{what} is not a single token; refusing to pass it across sudo"
        )
    try:
        parts = shlex.split(value)
    except ValueError as exc:
        raise CellError(
            f"{what} is not a single token; refusing to pass it across sudo"
        ) from exc
    if parts != [value]:
        raise CellError(
            f"{what} is not a single token; refusing to pass it across sudo"
        )
    return value


def _os_user_session_name(cell: Cell, requested_role: Optional[str]) -> str:
    """Session on the target user's tmux server.

    ``cell.tmux_session`` when set, otherwise the role being spawned. The
    caller's tmux session name is not consulted.
    """
    pinned = getattr(cell, "tmux_session", None)
    if isinstance(pinned, str) and pinned.strip():
        return _single_sudo_token(pinned.strip(), "tmux session name")
    role = requested_role or getattr(cell, "role", None)
    return _single_sudo_token(role, "tmux session name")


def _sudo_env() -> dict[str, str]:
    """PATH, TERM, and LANG only. Never the caller's HOME or a token."""
    env: dict[str, str] = {}
    for key in _SUDO_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def _resolved_on_path(name: str) -> str:
    """Absolute ``sudo`` or ``tmux`` from PATH, never a copy in the cwd.

    ``shutil.which`` is given a PATH with the cwd, ``"."``, and relative
    entries removed, so a planted ``./sudo`` is not the binary we exec.
    A relative result is refused rather than passed to exec.
    """
    try:
        cwd = Path.cwd().resolve()
    except OSError as exc:
        raise CellError(f"cannot resolve the working directory: {exc}") from exc
    kept: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry == "" or entry == ".":
            continue
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        try:
            if directory.resolve() == cwd:
                continue
        except OSError:
            continue
        kept.append(entry)
    found = shutil.which(name, path=os.pathsep.join(kept))
    if not found:
        raise CellError(
            f"{name!r} was not found on PATH; refusing a bare name"
        )
    path = Path(found)
    if not path.is_absolute():
        raise CellError(
            f"{name!r} resolved to a relative path {found!r}; refusing"
        )
    try:
        if path.resolve().parent == cwd:
            raise CellError(
                f"refusing {name!r} from the current directory ({found})"
            )
    except OSError as exc:
        raise CellError(f"could not resolve {name!r} ({found}): {exc}") from exc
    return str(path)


def _sudo_has_session_argv(
    sudo: str, tmux: str, os_user: str, session: str,
) -> list[str]:
    # `=session` is tmux's exact-match target, one element. Not an env assignment.
    return [sudo, "-iu", os_user, tmux, "has-session", "-t", f"={session}"]


def _sudo_attach_argv(
    sudo: str, tmux: str, os_user: str, session: str,
) -> list[str]:
    return [sudo, "-iu", os_user, tmux, "attach", "-t", session]


def _sudo_start_argv(
    sudo: str,
    os_user: str,
    role: str,
    *,
    new_instance: bool = False,
    no_starter: bool = False,
    passthrough: Optional[list[str]] = None,
    approval_policy: Optional[str] = None,
    codex_flags: Optional[list[str]] = None,
) -> list[str]:
    # Bare `swarph`, not a path under the caller's HOME. `sudo -i` resolves
    # it on the target user's PATH, and the cell yaml under that user's HOME.
    # Own flags sit before the hand-off marker. Passthrough stays behind `--`
    # so it reaches the provider and cannot become another sudo option.
    argv = [sudo, "-iu", os_user, "swarph", "spawn", role]
    if new_instance:
        argv.append("--new-instance")
    if no_starter:
        argv.append("--no-starter")
    if approval_policy is not None:
        argv.extend(["--approval-policy", approval_policy])
    argv.append(_OS_USER_HANDOFF)
    for i, token in enumerate(codex_flags or []):
        # sudo -i runs the target login shell; protect literal dollars and escapes.
        argv.append(quote(token, safe="") if i and codex_flags[i - 1] == "--model" else token)
    if passthrough:
        argv.append("--")
        argv.extend(passthrough)
    return argv


def _target_user_has_tmux_session(
    sudo: str, tmux: str, os_user: str, session: str, env: dict[str, str],
) -> bool:
    """Ask that user's tmux server, never the caller's, and never ``sudo -n``.

    A launch error is "no session": the caller then starts the cell as
    ``os_user``. It does not fall through to creating one as itself.
    """
    try:
        # lasting: sudo may ask for a password, and a limit would cut the typing off
        result = subprocess.run(
            _sudo_has_session_argv(sudo, tmux, os_user, session),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    return result.returncode == 0


def _spawn_as_os_user(
    os_user: str,
    role: str,
    session: str,
    *,
    dry_run: bool,
    new_instance: bool = False,
    no_starter: bool = False,
    passthrough: Optional[list[str]] = None,
    approval_policy: Optional[str] = None,
    codex_flags: Optional[list[str]] = None,
) -> int:
    """Attach to ``os_user``'s tmux session, starting the cell as that user first.

    ``sudo`` and ``tmux`` are absolute paths from PATH, not bare names.
    The env passed to sudo is PATH, TERM, and LANG only. When the session
    is absent the cell is started with ``sudo -iu <os_user> swarph spawn
    <role>`` so the yaml resolves under that user's HOME, then the same
    attach runs. ``--dry-run`` and ``--print-resolved`` print those commands
    and do not spawn sudo or tmux. This function never starts the cell as
    the caller.
    """
    role = _single_sudo_token(role, "role")
    session = _single_sudo_token(session, "tmux session name")
    try:
        sudo = _resolved_on_path("sudo")
        tmux = _resolved_on_path("tmux")
    except CellError as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1
    env = _sudo_env()
    attach = _sudo_attach_argv(sudo, tmux, os_user, session)
    start = _sudo_start_argv(
        sudo,
        os_user,
        role,
        new_instance=new_instance,
        no_starter=no_starter,
        passthrough=passthrough,
        approval_policy=approval_policy,
        codex_flags=codex_flags,
    )
    # No probe. A has-session call is a sudo, and these flags must not spawn one.
    if dry_run:
        print(shlex.join(start))
        print(shlex.join(attach))
        return 0
    if not _target_user_has_tmux_session(sudo, tmux, os_user, session, env):
        try:
            # lasting: sudo may ask for a password, and a limit would cut the typing off
            started = subprocess.run(start, env=env)
        except OSError as exc:
            print(
                f"swarph spawn: could not start the cell as {os_user}: {exc}",
                file=sys.stderr,
            )
            return 1
        if started.returncode != 0:
            return int(started.returncode)
    try:
        # execve with the minimal env. execv would inherit HOME and tokens.
        os.execve(attach[0], attach, env)
    except OSError as exc:
        print(f"swarph spawn: sudo attach failed ({exc})", file=sys.stderr)
        return 1
    return 0


def _swarph_reentry_binary() -> str:
    """Return this installation's console script when it is available.

    A psmux session is a new process, so a bare ``swarph`` command can resolve a
    stale global install ahead of the pipx executable that launched the session.
    Prefer the entry point beside the active Python environment; system installs
    without that sibling retain the portable PATH fallback.
    """
    suffix = ".exe" if sys.platform == "win32" else ""
    candidate = Path(sys.executable).with_name(f"swarph{suffix}")
    return str(candidate) if candidate.is_file() else "swarph"


def _powershell_quote(value: str) -> str:
    """Quote a literal for the PowerShell command passed to psmux."""
    return "'" + value.replace("'", "''") + "'"


def _reentry_env_assignments() -> list[tuple[str, str]]:
    """Env a new tmux session must be given. It inherits the server, not us.

    SWARPH_SPAWN is the loop guard. SWARPH_CHANNEL and SWARPH_CHANNEL_CELL
    are forwarded only when this process actually has them: a hop that drops
    them re-enters spawn with no channel, and the inner spawn never adds
    --channels (#975).
    """
    pairs = [("SWARPH_SPAWN", "1")]
    for key in ("SWARPH_CHANNEL", "SWARPH_CHANNEL_CELL"):
        value = os.environ.get(key) or ""
        if value:
            pairs.append((key, value))
    return pairs


def _tmux_session_command(
    tmux: str,
    name: str,
    cwd: Path,
    *,
    extra_args: Optional[list[str]] = None,
    spawn_role: Optional[str] = None,
) -> list[str]:
    """Build the create command for real tmux or Windows psmux.

    psmux accepts ``-- <cmd> [args]`` but not tmux's ``-c`` and ``-e`` flags.
    Set the working directory and loop-guard in its PowerShell child instead.
    """
    reentry = _swarph_reentry_binary()
    env_pairs = _reentry_env_assignments()
    spawn_arg = name if spawn_role is None else spawn_role
    tail = [spawn_arg, *(extra_args or [])]
    has_passthrough = "--" in (extra_args or [])
    if sys.platform == "win32":
        assigns = "; ".join(
            f"$env:{key}={_powershell_quote(value)}" for key, value in env_pairs
        )
        if has_passthrough:
            # Windows PowerShell's call operator can strip embedded quotes from
            # native argv. Give Start-Process a single Windows command line.
            native_args = _powershell_quote(subprocess.list2cmdline(["spawn", *tail]))
            script = (
                f"{assigns}; "
                f"$child = Start-Process -FilePath {_powershell_quote(reentry)} "
                f"-ArgumentList {native_args} -WorkingDirectory {_powershell_quote(str(cwd))} "
                "-NoNewWindow -Wait -PassThru -ErrorAction Stop; exit $child.ExitCode"
            )
            command_flag = "-EncodedCommand"
            command = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        else:
            quoted_tail = " ".join(_powershell_quote(part) for part in tail)
            command_flag = "-Command"
            command = (
                f"{assigns}; "
                f"Set-Location -LiteralPath {_powershell_quote(str(cwd))}; "
                f"& {_powershell_quote(reentry)} spawn {quoted_tail}"
            )
        return [
            tmux, "new-session", "-d", "-s", name, "--",
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            command_flag, command,
        ]
    cmd = [tmux, "new-session", "-d", "-s", name, "-c", str(cwd)]
    for key, value in env_pairs:
        cmd.extend(["-e", f"{key}={value}"])
    if (has_passthrough and spawn_role is None) or "--model" in (extra_args or []):
        # A standalone semicolon in tmux's own argv separates tmux commands.
        # A model is an opaque argv token too (including literal punctuation).
        cmd.append(shlex.join(["exec", reentry, "spawn", *tail]))
    else:
        cmd.extend([reentry, "spawn", *tail])
    return cmd


def _tmux_create_session(
    tmux: str,
    name: str,
    cwd: Path,
    *,
    extra_args: Optional[list[str]] = None,
    spawn_role: Optional[str] = None,
) -> bool:
    """Create the durable detached session that runs ``swarph spawn <name>``.

    Robust against a STALE session registration. When a multiplexer server dies
    uncleanly (operator closed the owning console, ``kill``, a crash) it can leave
    the session NAME registered with no live server behind it. On the native-Windows
    psmux build (``marlocarlo.psmux``) this poisons re-creation: ``new-session``
    becomes a SILENT no-op — it returns rc=0 but creates nothing — so the name can
    never come back. That is the exact failure that strands a peer's cell ("the
    session got killed and won't return"; verified on workstation-lc 2026-06-18).
    Real tmux on Linux/mac does not hit this, and the extra steps are a harmless
    no-op there (the create succeeds first try and the loop breaks immediately).

    So: clear any stale registration first (``kill-session`` — a no-op if the name
    is truly absent), then create. Because psmux clears the stale lock
    ASYNCHRONOUSLY (~1s observed), do NOT trust the create's exit code (rc=0 even on
    the silent no-op): VERIFY with ``has-session`` and retry until it actually
    materialises. Returns True once the session exists, False if it never appears.
    """
    create_cmd = _tmux_session_command(
        tmux, name, cwd, extra_args=extra_args, spawn_role=spawn_role,
    )
    # Clear a stale (server-less) registration; harmless if the name is truly absent.
    try:
        proc_limit.call(subprocess.run, 
            [tmux, "kill-session", "-t", f"={name}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
         timeout=proc_limit.COMMAND_S, role="command", site="spawn.1954")
    except OSError:
        return False
    for attempt in range(6):
        try:
            proc_limit.call(subprocess.run, 
                create_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
             timeout=proc_limit.COMMAND_S, role="command", site="spawn.1963")
        except OSError:
            return False
        if _tmux_has_session(tmux, name):
            return True
        time.sleep(0.4)  # let psmux's async stale-lock clear catch up, then retry
    return False


def _attach_tmux_in_windows_terminal(
    tmux: str, session_name: str, cwd: Path,
) -> bool:
    """Open a psmux viewport in a fresh Windows Terminal when needed.

    The cell remains in its existing named psmux session. Only the viewport moves
    out of an untrusted parent console, where psmux and the caller can otherwise
    contend for keyboard input. This is provider-generic: the same path serves
    Claude, Codex, and every other membrane launched through ``swarph spawn``.
    """
    if sys.platform != "win32" or not sys.stdout.isatty():
        return False
    if os.environ.get("SWARPH_WIN_ACK"):
        return False
    if not os.environ.get("SWARPH_FORCE_WT") and _console_is_genuine_wt():
        return False
    wt = shutil.which("wt")
    if not wt:
        return False
    try:
        subprocess.Popen(
            [wt, "-d", str(cwd), "--", tmux, "attach", "-t", session_name],
        )
    except OSError as exc:
        print(
            f"swarph spawn: Windows Terminal attach failed ({exc}); ",
            file=sys.stderr,
        )
        return False
    print(
        "swarph spawn: opened the psmux viewport in Windows Terminal "
        "to avoid parent-console input contention.",
        file=sys.stderr,
    )
    return True


def _launch_via_tmux(
    binary: str, argv: list[str], cwd: Path, session_name: str,
    *, passthrough: Optional[list[str]] = None,
    pane_flags: Optional[list[str]] = None,
) -> bool:
    """Run the claude cell inside a named tmux session — the single-command UX on
    EVERY OS (``swarph spawn <name>`` → create-or-attach the session, hand off).

    tmux provides its own PTY with correct VT-input handling, so claude's Ink TUI
    renders correctly inside a pane on every platform — and on Windows
    specifically this also dodges the conhost/PowerShell ``Enter``-inserts-``m``
    bug (the SGR ``m`` terminator leaking into stdin) that bites claude run
    directly in a PowerShell console. Running the cell in a *named* session makes
    it durable and supervisable on every OS: the sidecar/watchdog wake it via
    ``tmux send-keys -t <session>``, and any window is just a viewport
    (``tmux attach``) onto a session that survives every window close.

    Strategy (only reached in the OUTER, not-yet-in-tmux context):
      * session already exists  → attach a viewport (interactive only) and hand off;
      * session does not exist   → create it detached, running ``swarph spawn
        <name>`` as the session command (so ALL of spawn's membrane / env-scrub /
        starter-injection logic runs once inside the pane), then attach a viewport
        for an interactive operator.

    Loop safety (OS-agnostic): the session command re-enters ``swarph spawn
    <name>``, but that inner process runs with ``$TMUX`` set (tmux exports it into
    every pane), so it hits the ``$TMUX`` guard below — it neither re-decides tmux
    launch nor (on Windows) escapes to a WT window; it falls straight through to
    ``launch()``'s in-place ``execve``. No recursion is possible. This is also why
    the capture-at-birth ``claude-tmux@.service`` template
    (``tmux new-session "swarph spawn %i"``) composes cleanly: its inner spawn
    sees ``$TMUX`` and execs in place rather than re-creating.

    Attach mechanism is per-OS:
      * **POSIX (Linux/mac):** ``os.execv`` — a TRUE in-place replace, so this
        process *becomes* ``tmux attach`` (no intermediate process); on detach
        tmux exits and the shell returns. Never returns on success.
      * **Windows:** a BLOCKING ``subprocess.run`` — Windows ``os.exec*`` is
        emulated as spawn-and-exit (not a real replace), which would let the
        parent PowerShell regain the console and fight the attaching tmux for it
        (garbled input/render, observed on workstation-lc). A blocking child keeps
        ONE shared console; it returns True once the operator detaches.

    Returns True when it took over the launch (caller short-circuits ``run_spawn``
    with exit 0); False to fall through to the next strategy (on Windows: WT
    relaunch; everywhere: in-place exec).

    No-op (returns False) when:
      * we are ALREADY inside a tmux pane (``$TMUX`` set) — the cell belongs in THIS
        pane; let ``launch()`` exec claude in place. Primary loop-breaker;
      * we are inside a session WE spawned (``SWARPH_SPAWN`` set) — belt-and-
        suspenders loop-guard on top of ``$TMUX``;
      * ``tmux`` is not on PATH (real tmux on Linux/mac; psmux on Windows) —
        fall back to the standard launch (Windows: the WT rescue first).
    """
    if os.environ.get("TMUX"):
        return False
    if os.environ.get("SWARPH_SPAWN"):
        return False
    tmux = shutil.which("tmux")
    if not tmux:
        # No tmux-compatible multiplexer on PATH — fall back (Windows: WT rescue
        # / in-place). Surface a soft, actionable hint when interactive (Windows
        # users typically need psmux); stay silent on headless/respawn paths so
        # the watchdog/CI logs aren't spammed.
        if sys.stdout.isatty():
            from swarph_cli.multiplexer import find_multiplexer, multiplexer_hint
            if find_multiplexer() is None:
                print(f"swarph spawn: {multiplexer_hint()}", file=sys.stderr)
        return False

    interactive = sys.stdout.isatty()

    if not _tmux_has_session(tmux, session_name):
        # Create the durable session detached. The command re-enters spawn so the
        # membrane env-scrub + starter injection apply inside the pane; the inherited
        # $TMUX (and SWARPH_SPAWN) stop it from re-deciding. _tmux_create_session
        # also clears a stale (server-less) registration that would otherwise make
        # psmux's new-session a silent no-op and strand the cell.
        # pane_flags: spawn's own flags the pane must see (--approval-policy, #1934).
        pane_args = [*(pane_flags or []), *(["--", *passthrough] if passthrough else [])]
        if not _tmux_create_session(
            tmux, session_name, cwd,
            extra_args=pane_args or None,
        ):
            print(
                "swarph spawn: tmux session create failed (stale registration "
                "could not be cleared?); falling back to the standard launch.",
                file=sys.stderr,
            )
            return False

    # Interactive operator launch: attach the session IN THIS console as a
    # viewport. tmux's own PTY answers the Ink TUI's terminal queries on every OS
    # (and on Windows dodges the PowerShell Enter-inserts-'m' bug). The attach
    # mechanism is per-OS (see docstring): os.execv true-replace on POSIX, blocking
    # subprocess.run on Windows.
    #
    # A headless caller (watchdog A2 respawn, CI, piped stdout) leaves the session
    # running detached — the sidecar/watchdog reach it via send-keys, no attach.
    if interactive:
        if sys.platform == "win32":
            if _attach_tmux_in_windows_terminal(tmux, session_name, cwd):
                return True
            # Blocking child: Windows os.exec* is spawn-and-exit, so a true
            # in-place replace is unavailable — the blocking run keeps ONE shared
            # console (parent PowerShell -> swarph -> tmux). Returns True once the
            # operator detaches; then run_spawn returns 0.
            try:
                # lasting: tmux attach stays until the operator detaches
                subprocess.run([tmux, "attach", "-t", session_name])
                return True
            except OSError as exc:
                print(f"swarph spawn: tmux attach failed ({exc}); ", file=sys.stderr)
                # fall through to the detached note
        else:
            # POSIX: true in-place replace — this process BECOMES `tmux attach`,
            # the console IS the viewport, no intermediate process. Never returns
            # on success; only an exec failure falls through to the detached note.
            try:
                os.execv(tmux, [tmux, "attach", "-t", session_name])
            except OSError as exc:
                print(f"swarph spawn: tmux attach failed ({exc}); ", file=sys.stderr)
                # fall through to the detached note

    print(
        f"swarph spawn: cell running detached in tmux session '{session_name}' "
        f"— attach with `tmux attach -t {session_name}`.",
        file=sys.stderr,
    )
    return True


class ProviderMembrane:
    """Per-provider divergence boundary for ``swarph spawn``.

    Each concrete membrane encapsulates exactly how one provider differs:
    argv construction, binary resolution (+ not-found message), whether a
    pinned session UUID is used, any pre-launch step (e.g. the claude-only
    Windows Terminal relaunch + conhost warning), and the final
    chdir/env/exec sequence.

    Membranes are thin: they DELEGATE to the existing module-level helper
    functions rather than reimplementing them, so this refactor is purely a
    re-organization of the dispatch that previously lived inline in
    ``run_spawn`` as ``if cell.provider == ...`` blocks.
    """

    name: str = ""

    # Pane idle predicate (#682). Base is unimplemented on purpose: an
    # unknown / undeclared TUI returns "unknown", and the daemon treats
    # unknown as busy (defer). Fail closed, never open. Do NOT default
    # these to Claude's markers — that is how a union-of-all-TUIs false
    # idle injects into a busy cell.
    pane_busy_markers: tuple = ()
    pane_composer_prefixes: tuple = ()
    pane_empty_placeholders: tuple = ()
    pane_modal_markers: tuple = ()

    def pane_state(self, content: str) -> str:
        """idle | busy | modal | unknown. Algorithm lives in pane_probe."""
        return membrane_pane_state(self.name, content)

    def uses_pinned_session(self) -> bool:
        """True if ``run_spawn`` should mint/resume a pinned UUID.

        Claude pins a UUID via ``load_or_create_session_id``; codex and
        antigravity are fresh-session-per-spawn (``session_id = None`` /
        a human-readable placeholder).
        """
        return False

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        raise NotImplementedError

    def resolve_binary(self) -> Optional[str]:
        """Return the provider binary path, or None if not found."""
        raise NotImplementedError

    def binary_not_found_message(self) -> str:
        raise NotImplementedError

    #: The provider's env builder. Declared per membrane so every launch path
    #: obtains a SCRUBBED AND IDENTITY-STAMPED env from one place. The base
    #: default is deliberately the safe one: a membrane that forgets to declare
    #: it still gets the scrub and the #360 stamp, just not its provider-specific
    #: extras. FAILING TOWARD "scrubbed and stamped" is the only direction a
    #: default may fail in here.
    env_builder = staticmethod(_spawn_env_base)

    def apply_task_injection(self, cell: Cell, argv: list[str], text: str) -> None:
        """Deliver the assisted-memory restored task to THIS provider.

        Each CLI carries an out-of-band instruction differently, and the
        differences are not cosmetic: claude concatenates repeated
        ``--append-system-prompt``; grok's clap REJECTS a repeated flag;
        antigravity uses ``--prompt-interactive``; codex has no flag at all and
        takes it through AGENTS.md; muse has no such flag either and takes the
        prompt POSITIONALLY.

        >>> THIS WAS AN ``isinstance(membrane, ClaudeMembrane)`` / ``cell.provider
        == ...`` CHAIN IN run_spawn. <<< MuseMembrane subclasses ClaudeMembrane
        for its launch plumbing, so it matched the claude branch and was handed
        ``--append-system-prompt`` — A FLAG muse WOULD REJECT. An isinstance test
        answers "what is this built from", never "what does this accept", and
        the two stopped agreeing the moment a membrane reused another's
        plumbing. Base = deliver nothing, so a new provider is INERT rather than
        mis-injected.
        """
        return None

    def spawn_env(self, cell: Cell) -> dict[str, str]:
        """The env this membrane hands to ANY path that starts the provider.

        Exists because ``_relaunch_in_windows_terminal`` built its own
        ``{**os.environ}`` and launched the binary directly, bypassing both the
        billing scrub and the identity stamp. One accessor means a new launch
        path cannot silently invent a third env.
        """
        return type(self).env_builder(cell)

    def pre_launch(
        self, cell: Cell, binary: str, argv: list[str], *, no_banner: bool,
        session_name: Optional[str] = None,
        passthrough: Optional[list[str]] = None,
        pane_flags: Optional[list[str]] = None,
    ) -> Optional[int]:
        """Hook run after binary resolution, before launch.

        Return an int exit code to short-circuit ``run_spawn`` (the base does the
        named-tmux session launch for every provider; claude additionally relaunches
        in Windows Terminal). Return None to proceed. ``session_name`` is the
        operator-typed spawn name used as the tmux session identity for every provider.
        """
        # A named spawn runs the cell in a tmux session (durable + send-keys-
        # supervisable), for EVERY provider. No-op when unnamed / already inside
        # tmux / tmux absent (then fall through to None). tmux's PTY answers the
        # TUI's terminal queries so every provider's TUI renders correctly.
        pane_options = {"passthrough": passthrough} if passthrough else {}
        if pane_flags:
            pane_options["pane_flags"] = pane_flags
        if session_name and _launch_via_tmux(binary, argv, cell.cwd, session_name, **pane_options):
            return 0

        # conhost TUI auto-fix fallback (no tmux), for EVERY provider. On a legacy
        # Windows console, relaunch the session in Windows Terminal where VT-input
        # works. Returns 0 (and we exit this console) only when it actually
        # relaunched. HOISTED FROM ClaudeMembrane 2026-08-05 (#314): the rescue was
        # never claude-specific — only its call site was — and codex + antigravity,
        # the two providers that never inherited it, are exactly the two the
        # commander had been launching by hand.
        if _relaunch_in_windows_terminal(
            binary, argv, cell.cwd, lambda: self.spawn_env(cell)
        ):
            return 0

        # Still in a broken console (conhost with no wt.exe, or operator acked).
        # Warn unless suppressed. Inside a genuine Windows Terminal (confirmed by
        # ancestry, NOT the inheritable WT_SESSION) the TUI works, so no warning
        # fires there.
        if (
            sys.platform == "win32"
            and not no_banner
            and not os.environ.get("SWARPH_WIN_ACK")
            and not _console_is_genuine_wt()
        ):
            print(
                "swarph spawn: WARNING — legacy Windows console (conhost) and Windows "
                "Terminal (wt.exe) was not found, so the session couldn't be "
                "auto-relaunched. Agent TUIs mis-handle input here (claude: Enter "
                "inserts literal 'm'; codex: Enter exits the CLI). Install Windows "
                "Terminal (Microsoft Store) and re-run, or use WSL2. See "
                "docs/WINDOWS_KNOWN_ISSUES.md. Set SWARPH_WIN_ACK=1 to suppress and "
                "run here anyway.",
                file=sys.stderr,
            )
        return None

    def launch(self, cell: Cell, binary: str, argv: list[str]) -> int:
        """chdir + per-provider env + exec. CONCRETE in the base (#318).

        Every membrane's launch was the same three steps differing only in the
        env builder — which was ALREADY a class attribute (``env_builder``) —
        and each override had to re-discover the win32 branch on its own.
        Antigravity never did: it carried a bare ``os.execve`` for months,
        which on Windows is emulated as spawn-and-exit, NOT a replace — this
        Python process exits and a NEW provider process is spawned, so inside
        a tmux/psmux pane the pane's root command exits and the pane COLLAPSES
        with the provider orphaned (the v0.12.0 Windows breakage). A fix that
        lives in N overrides is a fix the (N+1)th membrane will miss; it lives
        here now, and a membrane that needs a different launch must override
        KNOWINGLY, not by copying the shape and dropping a branch.

          * POSIX: ``os.execve`` = a TRUE in-place replace; the provider
            inherits stdio/signals under the same PID, so when this IS a tmux
            pane's root command the pane keeps running the provider.
          * win32: a BLOCKING ``subprocess.run`` keeps THIS process alive as
            the pane root with the provider as its child, until it exits.

        argv[0] is the conventional argv0; the real exe is ``binary``.
        """
        try:
            os.chdir(cell.cwd)
        except OSError as exc:
            print(f"swarph spawn: cannot chdir to {cell.cwd}: {exc}",
                  file=sys.stderr)
            return 1
        env = self.env_builder(cell)
        env.update(_git_identity_env(cell))  # per-cell git author (RACI)
        if sys.platform == "win32":
            try:
                # lasting: the cell runs in the foreground until it exits
                return subprocess.run([binary, *argv[1:]], env=env).returncode
            except OSError as exc:
                print(f"swarph spawn: launch failed: {exc}", file=sys.stderr)
                return 1
        try:
            os.execve(binary, argv, env)
        except OSError as exc:
            print(f"swarph spawn: exec failed: {exc}", file=sys.stderr)
            return 1
        return 0  # unreachable on POSIX (execve replaces); for the type checker

    def memory_sync_files(self, cell) -> list:
        """Provider-specific memory files to snapshot: (repo-relative, source-abs)
        pairs. Base = none; each provider declares its own. The COMMON files
        (CURRENT_TASK.md) are handled provider-agnostically in memory_sync."""
        return []

    def memory_restore_dest(self, rel_parts, cell):
        """Where a provider-specific repo-relative path restores to (None = not
        mine; the common cwd files are restored by memory_sync)."""
        return None

    def memory_guard_file(self, cell):
        """The empty-guard file whose emptiness means 'skip sync' (None = no
        guard, always sync)."""
        return None


class ClaudeMembrane(ProviderMembrane):
    name = "claude"
    # Busy marker verified live 2026-09-03. Composer is `>` (mesh.py
    # _COMPOSER_MARKERS). Modal is the telemetry survey that stalls a wake.
    # Tuples sourced from pane_probe — session_bridge must not import spawn.
    pane_busy_markers = PANE_PREDICATES["claude"].busy_markers
    pane_composer_prefixes = PANE_PREDICATES["claude"].composer_prefixes
    pane_modal_markers = PANE_PREDICATES["claude"].modal_markers

    env_builder = staticmethod(_claude_env)
    def apply_task_injection(self, cell: Cell, argv: list[str], text: str) -> None:
        argv.extend(["--append-system-prompt", text])

    def uses_pinned_session(self) -> bool:
        return True

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        assert session_id is not None  # claude always pins a UUID
        return _build_claude_argv(
            cell, session_id, no_starter, passthrough,
            effective_role=effective_role,
        )

    def resolve_binary(self) -> Optional[str]:
        return shutil.which("claude")

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'claude' binary not found on PATH. "
            "Install Claude Code (https://docs.anthropic.com/claude/claude-code) "
            "or set PATH explicitly."
        )

    # NO pre_launch OVERRIDE. It collapsed into the base 2026-08-05 (#314) when the
    # Windows-Terminal rescue was hoisted: claude's "extra" was the whole body, and
    # keeping an override that only calls super() is how a provider-generic step
    # gets re-narrowed later. Same collapse GrokMembrane took in the #129 tmux hoist.

    # NO launch OVERRIDE — the base carries chdir + env_builder + the win32
    # blocking branch (#318). The env lore that lived here: _claude_env scrubs
    # billing-redirect vars (ANTHROPIC_BASE_URL/AUTH_TOKEN) and sets
    # SWARPH_SPAWN=1 so an install-hook SessionStart skips double-injection.

    def memory_sync_files(self, cell) -> list:
        files = []
        if (cell.cwd / "CLAUDE.md").exists():
            files.append(("CLAUDE.md", cell.cwd / "CLAUDE.md"))
        mem_dir = Path.home() / ".claude"
        if (mem_dir / "MEMORY.md").exists():
            files.append(("MEMORY.md", mem_dir / "MEMORY.md"))
        for p in mem_dir.glob("memory/*.md"):
            files.append((f"memory/{p.name}", p))
        if (mem_dir / "inbox-cursor").exists():
            files.append(("inbox-cursor", mem_dir / "inbox-cursor"))
        return files

    def memory_restore_dest(self, rel_parts, cell):
        if rel_parts[0] == "MEMORY.md":
            return Path.home() / ".claude" / "MEMORY.md"
        if rel_parts[0] == "memory":
            return Path.home() / ".claude" / Path(*rel_parts)
        if rel_parts[0] == "inbox-cursor":
            return Path.home() / ".claude" / "inbox-cursor"
        return None

    def memory_guard_file(self, cell):
        return cell.cwd / "CLAUDE.md"


class CodexMembrane(ProviderMembrane):
    name = "codex"
    # Composer is `›` (gpt-ops live capture, mesh.py). Busy marker is the
    # same interrupt affordance Codex shares with Claude when a turn runs.
    pane_busy_markers = PANE_PREDICATES["codex"].busy_markers
    pane_composer_prefixes = PANE_PREDICATES["codex"].composer_prefixes

    env_builder = staticmethod(_scrubbed_codex_env)
    def apply_task_injection(self, cell: Cell, argv: list[str], text: str) -> None:
        # codex has NO flag for this: the instruction goes through AGENTS.md.
        # A file, not argv — which is why this seam takes `argv` and returns
        # None rather than returning a list.
        agents_md = cell.cwd / "AGENTS.md"
        if agents_md.exists():
            content = agents_md.read_text(encoding="utf-8")
            if "CURRENT_TASK.md" not in content:
                agents_md.write_text(text + "\n\n" + content, encoding="utf-8")
        else:
            agents_md.write_text(text, encoding="utf-8")

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        return _build_codex_argv(cell, passthrough)

    def resolve_binary(self) -> Optional[str]:
        return shutil.which("codex")

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'codex' binary not found on PATH. "
            "Install Codex CLI or set PATH explicitly."
        )

    # NO launch OVERRIDE — base carries it (#318). #314's lesson stays: with the
    # process cwd correct, _build_codex_argv passes `-C .` and no path-shaped
    # string crosses the exec boundary (an absolute Windows path with spaces
    # re-splits there).

    def memory_sync_files(self, cell) -> list:
        files = []
        if (cell.cwd / "AGENTS.md").exists():
            files.append(("AGENTS.md", cell.cwd / "AGENTS.md"))
        return files

    def memory_guard_file(self, cell):
        return cell.cwd / "AGENTS.md"


class AntigravityMembrane(ProviderMembrane):
    name = "antigravity"


    env_builder = staticmethod(_agy_env)
    def apply_task_injection(self, cell: Cell, argv: list[str], text: str) -> None:
        argv.extend(["--prompt-interactive", text])

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        return _build_agy_argv(cell, no_starter, passthrough)

    def resolve_binary(self) -> Optional[str]:
        provider_bin = shutil.which("agy")
        if provider_bin is None:
            home_local = Path.home() / ".local" / "bin" / "agy"
            if home_local.exists():
                provider_bin = str(home_local)
        return provider_bin

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'agy' binary not found on PATH. "
            "Install Antigravity CLI or set PATH explicitly."
        )

    # NO launch OVERRIDE — and this one is the card's specimen: antigravity's
    # override carried a BARE os.execve for months, the only membrane with no
    # win32 blocking branch. The base carries it now (#318). #314's lesson
    # stays: `--add-dir` embeds the cwd in argv, so the chdir is load-bearing.

    def memory_sync_files(self, cell) -> list:
        files = []
        if (cell.cwd / "GEMINI.md").exists():
            files.append(("GEMINI.md", cell.cwd / "GEMINI.md"))
        if (cell.cwd / "inbox-cursor.json").exists():
            files.append(("inbox-cursor.json", cell.cwd / "inbox-cursor.json"))
        gemini_tmp = Path.home() / ".gemini" / "tmp"
        if gemini_tmp.is_dir():
            for proj_dir in gemini_tmp.iterdir():
                if proj_dir.is_dir():
                    for p in proj_dir.glob("memory/*.md"):
                        files.append((f"tmp/{proj_dir.name}/memory/{p.name}", p))
        history_proj = Path.home() / ".gemini" / "history" / ".project_root"
        if history_proj.exists():
            files.append(("history/.project_root", history_proj))
        return files

    def memory_restore_dest(self, rel_parts, cell):
        if rel_parts[0] in ("tmp", "history"):
            return Path.home() / ".gemini" / Path(*rel_parts)
        return None

    def memory_guard_file(self, cell):
        return cell.cwd / "GEMINI.md"


def _scrub_vibe_namespace(env: dict[str, str]) -> None:
    """DENY-BY-DEFAULT scrub of the VIBE_*/MISTRAL_* namespace.

    Same reasoning as the grok scrub, and the same closure: an inherited
    ``VIBE_HOME``/``VIBE_CONFIG_DIR`` (or any future redirect var) would defeat
    the isolated HOME silently, and a ``MISTRAL_API_KEY`` in the operator's
    environment would move the cell OFF the $0 subscription path onto a metered
    one WITHOUT ANY VISIBLE CHANGE — a billing leak that reads as working.
    Allowlist nothing: vibe falls back to its own defaults plus the linked
    credential.

    >>> WHAT THE SCRUB ACTUALLY BUYS IS **PRECEDENCE**, NOT A BILLING FORK.
    (drop-on-meta-edge, seat-A on PR #181, correcting BOTH lab AND a
    reconciliation lab had already enshrined here as load-bearing.) <<<
    There is NO subscription-vs-metered fork in vibe 2.23.3: `~/.vibe/.env` IS
    an env-var source, so a key from the process env and a key from the file
    TERMINATE AT THE SAME `os.environ['MISTRAL_API_KEY']` against one api_base.
    THE PLAN IS A PROPERTY OF THE KEY, NOT OF WHERE IT CAME FROM.
    What the scrub prevents is an INHERITED VALUE SHADOWING THE LINKED FILE —
    the cell running on the operator's shell key instead of its own login key —
    plus closing the whole VIBE_* redirect namespace. Both real, neither a
    billing fork.
    KEEP THE SCRUB. FIX THE REASON: the earlier "two channels, opposite correct
    answers" story justified only half of what this does (deny the env) and
    invented a mechanism that does not exist. A future reader hunting that fork
    would either weaken the scrub as superstition or build a guard for nothing.
    >>> RESOLVED FROM VENDOR SOURCE, NOT FROM ARGUMENT (drop-on-meta-edge, no
    auth probe and no spawn — vibe 2.23.3's own code): <<<
      core/config/vibe_schema.py:83-90 loads `.env` into `environ` ONLY where the
      key is unset, with their comment: "An explicit non-empty process/shell
      value wins over the .env file."
      setup/auth/auth_state.py models the sources as ONE RANKED AXIS —
      PROCESS_ENV > VIBE_HOME_ENV_FILE > OS_KEYRING — with one provider entry,
      one api_base, one api_key_env_var. THERE IS NO PLAN OR TIER CONCEPT.
    So: no subscription-vs-metered fork exists, and the scrub's real job is
    PRECEDENCE — without it an inherited shell key SHADOWS the cell's own linked
    `.env` and the cell runs on the operator's credential.

    AND THE CELL GENOME'S CONTRARY CLAIM ("the key IS the subscription path;
    scrubbing BREAKS the cell") IS NOT WRONG — IT IS TRUE OF A DIFFERENT
    TOPOLOGY. The swarph-mesh ADAPTER lane runs an EPHEMERAL VIBE_HOME with NO
    `.env` file, so there process env is the ONLY channel and the key must
    survive. >>> A TRUE FACT MIGRATED FROM ONE LANE TO THE OTHER AND KEPT ITS
    CONFIDENCE. That is why three accounts disagreed while each was grounded in
    something real. <<<
    """
    # NOTE: this scrubs VIBE_HOME too. _vibe_env SETS IT AFTER calling this, so
    # the inherited value is closed and the membrane's own value is authoritative
    # — order is load-bearing, and inverting it would let an operator's shell
    # VIBE_HOME silently win over the cell's isolation.
    for key in [k for k in env if k.startswith(("VIBE_", "MISTRAL_"))]:
        env.pop(key, None)


def _link_vibe_credential(dest: Path) -> None:
    """Link the operator's ``~/.vibe/.env`` into the cell's isolated ``.vibe``.

    The cell gets the operator's SUBSCRIPTION credential (the $0 path) while
    keeping its own history/config/sessions. Symlink, not copy: a copy is a
    second credential on disk that never rotates when the original does.
    ABSENT SOURCE IS NOT AN ERROR — the cell starts unauthenticated and vibe says
    so itself, which is a better failure than a spawn refusing for a reason the
    operator cannot see.

    >>> BUT A FAILED SYMLINK IS NOT AN ABSENT SOURCE, AND THE FIRST DRAFT OF THIS
    FUNCTION RENDERED THEM IDENTICALLY. <<< A bare `except OSError: pass` also
    swallows permissions, cross-device, a dangling dest, a read-only cwd — real
    errors — and the cell then starts unauthenticated WITH NO SIGNAL,
    indistinguishable from the intended case. That is FAILURE RENDERED AS
    ABSENCE, the family this mesh has been carding all week.
    So the two are split: if the operator HAS a credential and we could not link
    it, WE KNOW something went wrong and we say so. (gpu-wsl, reviewing PR #181 —
    a defect I did not ask about.)
    """
    src = Path.home() / ".vibe" / ".env"
    try:
        if dest.exists() or dest.is_symlink():
            return
    except OSError:
        return
    if not src.exists():
        return  # intended, documented: no operator credential to share
    try:
        dest.symlink_to(src)
    except OSError as exc:
        # LOUD, because the operator demonstrably had a credential and the cell
        # did not get it. Not fatal — vibe will report unauthenticated itself —
        # but never silent, or the two causes stay indistinguishable.
        print(
            f"swarph spawn: could not link the vibe credential "
            f"{src} -> {dest}: {exc}. The cell will start UNAUTHENTICATED "
            f"even though an operator credential exists.",
            file=sys.stderr,
        )


def _vibe_env(cell: Cell) -> dict[str, str]:
    """Subscription env for a local ``vibe`` CELL ($0 Mistral subscription).

    HOME -> an ISOLATED dir inside the cell cwd, with the operator's
    ``~/.vibe/.env`` linked in, so the cell's vibehistory / config / logs never
    mix with the operator's personal ``~/.vibe``.
    MESH_GATEWAY_TOKEN is deliberately NOT popped — identical posture to the
    other membranes: the cell inherits the gateway token so its mesh DMs work
    out of the box, and popping it here would silently MUTE the cell.
    """
    env = _spawn_env_base(cell)
    _scrub_vibe_namespace(env)
    # >>> VIBE_HOME, **NOT** A FAKE $HOME — AND THIS IS WHAT CLOSES BLOCKER C
    # RATHER THAN DOCUMENTING IT. (drop-on-meta-edge seat-A; the mechanism was
    # already written in the cell genome at ~/.config/swarph/cells/mistral.yaml:
    # "vibe honours $VIBE_HOME natively... No fake-$HOME trick needed (grok needs
    # one; vibe does not).") <<<
    # VERIFIED BY EXECUTION: `VIBE_HOME=<tmp> vibe --check-upgrade` writes
    # cache.toml / vibehistory / logs / trusted_folders.toml directly into <tmp>
    # — a FLAT layout, no `.vibe` subdir.
    #
    # WHY IT MATTERS BEYOND TIDINESS: a fake $HOME RELOCATES EVERY Path.home()
    # LOOKUP IN THE PROCESS, so the cell loses
    # ~/.config/swarph/<self>.peer_token, ~/.swarph/secrets.toml, brain_ask and
    # the codegraph hook — "the membrane builds the very blindness it then falls
    # back from" (gpu-wsl). grok pays that price because grok has no alternative;
    # VIBE DOES, so paying it here would be a cost with no purchase.
    # HOME therefore stays the operator's, and ONLY vibe's own state moves.
    vibe_home = cell.cwd / _VIBE_CELL_HOME_SUBDIR
    vibe_home.mkdir(parents=True, exist_ok=True)
    _link_vibe_credential(vibe_home / ".env")
    env["VIBE_HOME"] = str(vibe_home)
    return env


def _build_vibe_argv(
    cell: Cell,
    no_starter: bool,
    passthrough: list[str],
) -> list[str]:
    """Build the ``vibe`` cell argv. Grounded against real vibe 2.23.3.

    INTERACTIVE TUI, not ``-p``: ``-p`` is programmatic one-shot ("send prompt,
    output response, and exit"), which is the opposite of a durable cell.

    >>> TWO DIFFERENT AXES, AND THE FIRST DRAFT CONFLATED THEM (drop-on-meta-edge,
    seat-A): <<<
      · ``--auto-approve`` / ``--yolo`` RELAX TOOL APPROVAL. DELIBERATELY ABSENT —
        a membrane must not widen a security posture on the operator's behalf.
        Verified: vibe's `default` agent requires approval per tool call and is
        the schema default, so omitting them genuinely achieves that posture.
        The autonomy axis belongs in cell.yaml as an explicit opt-in, like grok's
        ``always_approve``.
      · ``--trust`` IS NOT A TOOL-APPROVAL FLAG. vibe's own help: "Trust the
        working directory FOR THIS INVOCATION ONLY (not persisted to
        trusted_folders.toml). Skips the trust prompt. USE THIS FOR
        NON-INTERACTIVE AUTOMATION." It is session-scoped, explicitly
        non-persistent, and documented for exactly this case.
    >>> REFUSING IT INVERTED THE VERY BAR IT WAS MEANT TO PROTECT: a detached
    cell with nobody at the keyboard hits the trust modal, AND THE ONLY
    AFFIRMATIVE ANSWERS THERE ARE THE PERSISTENT ONES. So withholding the
    session-scoped flag FORCES THE PERSISTENT WRITE — a strictly wider posture,
    reached by trying to be conservative. <<<

    The starter prompt is passed POSITIONALLY (vibe's ``PROMPT`` arg: "initial
    prompt to start the interactive session with"), which is the only identity
    channel vibe's surface offers — it has no ``--system-prompt-override``
    sibling. ``--agent NAME`` is a PROFILE selector, not a prompt: passing a
    swarph role there would select a non-existent agent, not confer identity.
    """
    argv = ["vibe", "--trust"]
    if not no_starter and cell.starter_prompt_path:
        starter = read_starter_prompt(cell)
        if starter:
            argv.append(starter)
    argv.extend(passthrough)
    return argv


#: Cursor cell data dir, created INSIDE the cell cwd. GROUNDED against
#: cursor-agent 2026.08.11 by execution on 2026-08-17, and the grounding is what
#: picks ``CURSOR_DATA_DIR`` over the isolated-$HOME shape grok/vibe use:
#:   * ``CURSOR_DATA_DIR=<tmp> agent status`` -> "✓ Logged in", and <tmp> receives
#:     the ``projects/`` state. The data dir isolates cell state and leaves auth
#:     ALONE.
#:   * ``HOME=<tmp> agent status`` -> "Not logged in". A relocated HOME BREAKS
#:     auth, because ``auth.json`` resolves off the CONFIG dir, not the data dir
#:     (vendor ``getAuthFilePath``: win32 ``%APPDATA%/Cursor``, darwin
#:     ``~/.cursor``, else ``$XDG_CONFIG_HOME``|``~/.config`` + ``/cursor``).
#: So the cell relocates ONLY the data dir. It keeps the operator's subscription
#: auth (the $0 path, WITHOUT a credential symlink — nothing to link, because the
#: dir holding it is deliberately not moved), and it keeps ``Path.home()`` intact
#: so ``~/.config/swarph/<self>.peer_token``, ``~/.swarph/secrets.toml`` and the
#: codegraph hook still resolve. That is VibeMembrane's lesson — a fake $HOME
#: costs the cell its own mesh identity — paid here at zero cost.
#: >>> AND ``$XDG_CONFIG_HOME`` MUST NOT BE RELOCATED EITHER, for BOTH reasons at
#: once: it is where cursor reads auth.json AND where swarph reads its own cells
#: dir + peer token. It looks like the tidier isolation knob and it is the one
#: that breaks both sides. <<<
_CURSOR_CELL_DATA_SUBDIR = ".cursor-cell"

#: Cursor cell env: DENY-BY-DEFAULT over the cursor namespace. Allowlist only a
#: var the cell genuinely needs to RECEIVE from the parent — none today.
_CURSOR_ENV_ALLOWLIST: frozenset = frozenset()

#: Valid ``sandbox:`` values for a cursor cell — cursor's own vocabulary
#: (``--sandbox <enabled|disabled>``), NOT codex's workspace-write/read-only.
_CURSOR_SANDBOX_VALUES = frozenset({"enabled", "disabled"})


def _scrub_cursor_namespace(env: dict[str, str]) -> None:
    """DENY-BY-DEFAULT scrub of the ``CURSOR_*`` / ``__CURSOR*`` namespace.

    ``CURSOR_API_KEY`` and ``CURSOR_AUTH_TOKEN`` already fall to the shared
    suffix sweep. ``CURSOR_API_ENDPOINT`` does NOT — it is neither ``*_API_KEY``
    nor ``*_BASE_URL`` — and it IS the redirect: vendor source defaults the
    endpoint to ``process.env.CURSOR_API_ENDPOINT``, so an inherited one moves
    the cell off the subscription endpoint with nothing about the session looking
    different. ``CURSOR_DATA_DIR`` is the other half: inherited, it points the
    cell back at the operator's ``~/.cursor`` and silently undoes the isolation
    this membrane exists to create. Enumerating those two re-opens on the next
    release (the same whack-a-mole the grok scrub refuses), so deny the namespace
    and let cursor fall back to its built-in defaults plus the operator auth file.

    ``__CURSOR*`` is included because ``__CURSOR_SANDBOX_ENV_RESTORE`` is a
    RESTORE HOOK, not a value: the cursor sandbox shell wrapper evals it, so
    whatever a parent put there can outlive a scrub of the variables themselves.
    (Measured payload on this box is only ``CURSOR_CONVERSATION_ID`` — the
    objection is the mechanism, not today's contents.) It appears only when a
    cell is spawned FROM a cursor session, where none of it means anything to the
    cell.
    """
    for key in [
        k for k in env
        if k.startswith(("CURSOR_", "__CURSOR"))
        and k not in _CURSOR_ENV_ALLOWLIST
    ]:
        env.pop(key, None)


def _cursor_data_dir(cell: Cell) -> Path:
    """The cell's private cursor state root (``<cwd>/.cursor-cell``)."""
    return cell.cwd / _CURSOR_CELL_DATA_SUBDIR


def _cursor_env(cell: Cell) -> dict[str, str]:
    """Subscription env for a local ``cursor-agent`` CELL ($0 Cursor plan).

    On top of the canonical billing scrub: the namespace deny (see
    ``_scrub_cursor_namespace``) and a cell-private ``CURSOR_DATA_DIR`` so the
    cell's chats / projects / cli-config never mix with the operator's
    ``~/.cursor``. HOME and ``XDG_CONFIG_HOME`` are deliberately untouched — see
    ``_CURSOR_CELL_DATA_SUBDIR`` for the probes that decided that.

    MESH_GATEWAY_TOKEN is deliberately NOT popped — same as every other
    membrane, the cell inherits the gateway token so its mesh DMs work out of
    the box.
    """
    env = _spawn_env_base(cell)
    # ORDER IS LOAD-BEARING: the scrub removes an inherited CURSOR_DATA_DIR and
    # this sets the cell's own AFTER, so the membrane's value is authoritative.
    # Inverted, an operator's shell CURSOR_DATA_DIR silently wins and the cell
    # writes into the operator's state — isolation that reads as working.
    _scrub_cursor_namespace(env)
    data_dir = _cursor_data_dir(cell)
    data_dir.mkdir(parents=True, exist_ok=True)
    env["CURSOR_DATA_DIR"] = str(data_dir)
    return env


def _cursor_sandbox(cell: Cell) -> Optional[str]:
    """The cell's declared ``--sandbox`` value, or None to leave it to cursor.

    >>> DELIBERATELY NOT DEFAULTED, AND THAT IS THE OPPOSITE OF WHAT agy DOES. <<<
    agy defaults its sandbox ON because firejail's availability is knowable from
    this box. Cursor's sandbox is a kernel/OS-level facility whose behavior on
    the SECOND validated environment — Windows/psmux — cannot be probed from
    here, and ``--sandbox`` OVERRIDES cursor's own config. Forcing a value is
    therefore the one choice that can make a cell fail to start on the platform
    we cannot test, and it buys nothing cursor's own default does not already
    give. So: silent unless cell.yaml declares it, and loud when it declares
    nonsense (a codex-shaped ``workspace-write`` raises here rather than being
    forwarded to a CLI that would reject it after the pane is already up).
    """
    sandbox = getattr(cell, "sandbox", None)
    if sandbox is None:
        return None
    if sandbox not in _CURSOR_SANDBOX_VALUES:
        raise CellError(
            f"cell.yaml: sandbox {sandbox!r} is not valid for provider "
            f"'cursor'. Valid values: {sorted(_CURSOR_SANDBOX_VALUES)}."
        )
    return sandbox


def _cursor_has_prior_chat(cell: Cell) -> bool:
    """True if this cell has a cursor chat for ``--continue`` to land on.

    >>> THE GUARD THAT KEEPS EVERY GENESIS SPAWN ALIVE. <<< ``--continue`` is not
    a graceful-fresh-start flag here: cursor rewrites it to ``--resume "-1"``,
    resolves it via ``getLatestChatId()``, and on an empty store calls
    ``exit(1, "No previous chats found.")``. MEASURED — exit code 1 on a virgin
    data dir, vendor source read afterwards to confirm the mechanism. An
    UNCONDITIONAL ``--continue`` (which is exactly what the agy membrane does,
    because agy DOES start fresh gracefully) would make the FIRST spawn of every
    cursor cell die instantly inside a multiplexer pane that then collapses:
    "tmux session created, no agent" — the same shape as the v0.12.0 Windows
    breakage, arriving through argv instead of exec semantics.
    ONE PROVIDER'S GRACEFUL FLAG IS ANOTHER'S IMMEDIATE EXIT. The analogy was the
    trap; the probe was two commands.

    Evidence is read from the cell's OWN data dir, and the isolation is what
    makes "has a prior chat" a local question at all:
      * ``<data>/chats/<md5(abs cwd)>/`` — the interactive store. md5-of-
        resolved-path is vendor-side, not invented here (verified: md5 of
        ``/home/ubuntu`` equals the live chats subdir name).
      * ``<data>/projects/*/agent-transcripts/*/`` — print-mode runs leave
        transcripts and no ``chats/`` dir at all, so the primary probe alone
        answers "no" for a cell whose only history came through ``-p``.

    FAILS TOWARD FRESH, DELIBERATELY. If cursor moves its layout both probes go
    False, ``--continue`` is omitted, and the cell starts a NEW chat — it loses
    continuity, which is recoverable and visible. The other direction emits
    ``--continue`` into a store that cannot satisfy it and the cell does not
    start at all. Never raises, for the same reason.
    """
    data_dir = _cursor_data_dir(cell)
    try:
        digest = hashlib.md5(
            str(Path(cell.cwd).resolve()).encode("utf-8")
        ).hexdigest()
        chat_dir = data_dir / "chats" / digest
        if chat_dir.is_dir() and any(chat_dir.iterdir()):
            return True
        projects = data_dir / "projects"
        if projects.is_dir():
            for project in projects.iterdir():
                transcripts = project / "agent-transcripts"
                if transcripts.is_dir() and any(transcripts.iterdir()):
                    return True
    except OSError:
        return False
    return False


def _build_cursor_argv(
    cell: Cell, no_starter: bool, passthrough: list[str]
) -> list[str]:
    """The interactive ``cursor-agent`` TUI as a durable swarph cell.

    ``--trust`` is REQUIRED, not a convenience. A detached cell in a workspace
    the cell's own (fresh, isolated) data dir has never trusted stops with "To
    proceed, you can either: run 'agent' interactively to decide / pass --trust,
    --yolo, or -f if you trust this directory" — measured, non-interactively.
    So withholding the NARROW flag leaves only the WIDE ones on the table, the
    same inversion VibeMembrane's ``--trust`` documents. Cursor does persist the
    answer, but to ``<CURSOR_DATA_DIR>/projects/<slug>/.workspace-trusted``,
    which for a cell IS cell-private state — the write never reaches the
    operator's ``~/.cursor``. (That containment is a PROPERTY OF THE ISOLATED
    DATA DIR, not of the flag: without the isolation this would be the
    persistent-write posture vibe's flag was chosen to avoid.)

    NO ``-p``/``--print``: that is send-one-prompt-and-exit, and a cell that
    exits after one turn is not a cell. NO ``--force`` / ``--yolo`` /
    ``--auto-review``: widening tool approval is cell.yaml's to do explicitly,
    never the membrane's default.

    NO ``--workspace`` / ``--add-dir``: ``launch`` chdirs to ``cell.cwd`` and
    cursor defaults its workspace to the cwd, so no path-shaped string crosses
    the exec boundary (#314 — an absolute Windows path containing spaces
    re-splits there).

    The starter is POSITIONAL because cursor's surface has no system-prompt
    sibling (no ``--append-system-prompt`` / ``--system-prompt-override``); the
    positional prompt is the only identity channel, as with vibe. Verified
    compatible with ``--continue`` in the same argv.
    """
    argv = ["cursor-agent", "--trust"]
    if _cursor_has_prior_chat(cell):
        argv.append("--continue")
    sandbox = _cursor_sandbox(cell)
    if sandbox is not None:
        argv.extend(["--sandbox", sandbox])
    if not no_starter and cell.starter_prompt_path:
        starter = read_starter_prompt(cell)
        if starter:  # skip an empty starter file (matches claude/grok membranes)
            argv.append(starter)
    argv.extend(passthrough)
    return argv


def _build_cursor_print_argv(cell: Cell, prompt: str) -> list[str]:
    """Headless one-shot for DM delivery (#454). Not a cell.

    ``--print`` is send-one-prompt-and-exit. Interactive spawn MUST NOT use it
    (a cell that exits after one turn is not a cell). Delivery MUST: this is
    how a cursor cell receives a DM without send-keys into a TUI.

    ``--continue`` (not bare ``--resume``) when a prior chat exists: ``--resume``
    without a chat id can select a session, which is a TTY prompt. ``--continue``
    is the same continuity the interactive membrane already measured.

    ``--output-format json`` (not text) because the RESULT ENVELOPE is the only
    machine-readable success signal: measured 2026-08-23 (cursor-agent
    2026.08.11), a hard failure (unknown ``--model``) prints prose to stderr and
    exits **0** with NO envelope on stdout. In text mode a failure and a
    successful answer are the same shape. Success therefore = exit 0 AND a
    ``{"type":"result","is_error":false}`` line; anything else is
    transport-incomplete (#184's class, confirmed live).

    NO ``--force`` / ``--yolo`` / ``--auto-review``: headless must not quietly
    become unapproved-execution. Same posture as the TUI argv.
    """
    if not str(prompt).strip():
        raise ValueError("cursor --print delivery needs a non-empty prompt")
    argv = ["cursor-agent", "--trust", "--print", "--output-format", "json"]
    if _cursor_has_prior_chat(cell):
        argv.append("--continue")
    sandbox = _cursor_sandbox(cell)
    if sandbox is not None:
        argv.extend(["--sandbox", sandbox])
    argv.append(prompt)
    return argv


def run_cursor_print(cell: Cell, prompt: str, *, timeout: Optional[float] = None) -> int:
    """Block until ``cursor-agent --print`` exits. The ENVELOPE is the transport.

    Launching is not success (#184) — and measured 2026-08-23, neither is the
    exit code: a hard failure can exit 0 with no result envelope on stdout
    (the error prose goes to stderr). Success = returncode 0 AND a
    ``{"type":"result", ..., "is_error": false}`` line in stdout. Exit 0
    without that envelope returns 1 (transport-incomplete); a nonzero
    returncode is passed through unchanged.

    This is Cursor-specific on purpose — see #454: a shared ProviderMembrane
    headless seam with Codex would be a false abstraction across two session
    models.
    """
    argv = _build_cursor_print_argv(cell, prompt)
    # Resolve here, not via CursorMembrane(), because this helper sits above
    # the class in the file. Same search order as CursorMembrane.resolve_binary.
    binary = None
    for name in ("cursor-agent", "agent"):
        found = shutil.which(name)
        if found:
            binary = found
            break
    if binary is None:
        for name in ("cursor-agent", "agent"):
            home_local = Path.home() / ".local" / "bin" / name
            if home_local.exists():
                binary = str(home_local)
                break
    if not binary:
        print(
            "swarph spawn: neither 'cursor-agent' nor 'agent' found on PATH. "
            "Install the Cursor Agent CLI (curl https://cursor.com/install -fsS "
            "| bash) or set PATH explicitly.",
            file=sys.stderr,
        )
        return 127
    env = _cursor_env(cell)
    env.update(_git_identity_env(cell))
    try:
        if timeout is None:
            # lasting: a cursor print with no caller limit runs until the agent exits
            completed = subprocess.run(
                [binary, *argv[1:]],
                cwd=str(cell.cwd),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        else:
            completed = proc_limit.call(
                subprocess.run,
                [binary, *argv[1:]],
                cwd=str(cell.cwd),
                env=env,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                role="command",
                site="spawn.3017",
            )
    except subprocess.TimeoutExpired:
        return 124
    except OSError as exc:
        print(f"swarph: cursor --print launch failed: {exc}", file=sys.stderr)
        return 1
    if completed.returncode != 0:
        return int(completed.returncode)
    # Exit 0 is not the transport (measured: a hard failure can exit 0 with
    # the error on stderr and NO envelope on stdout). The result envelope is.
    if _print_result_succeeded(completed.stdout or ""):
        return 0
    print("swarph: cursor --print exited 0 but emitted no success envelope — "
          "transport-incomplete", file=sys.stderr)
    return 1


def _print_result_succeeded(stdout: str) -> bool:
    """True iff stdout carries a ``result`` envelope that is not an error.

    stream-json/text modes emit other line shapes; only the terminal
    ``{"type":"result"}`` object settles the transport. Malformed JSON lines
    are skipped, not fatal — the envelope is what matters, not the chatter.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "result":
            return not bool(obj.get("is_error"))
    return False


class GrokMembrane(ProviderMembrane):
    """Local ``grok`` CLI as a durable swarph CELL ($0 OIDC / subscription).

    The CELL path — NOT the swarph-mesh ``--provider grok`` one-shot metered
    lane: exec the local ``grok`` agent TUI with an ISOLATED HOME inside the
    cell cwd (so the cell's sessions/memory/auth never mix with the operator's
    personal grok), launched in a NAMED tmux session (same mechanism as the
    claude cell) so it is durable + supervisable and lands in its OWN session,
    never a window of another cell's session.

    Session model (``uses_pinned_session`` False): grok mints and OWNS its own
    cwd-keyed session UUIDs (``$HOME/.grok/sessions/<enc-cwd>/<uuid>``) and its
    ``--resume`` REQUIRES a pre-existing one — unlike claude ``--session-id``,
    which mints. So the cell does NOT carry a swarph-pinned UUID; it relies on
    grok's own ``--continue`` (resume most-recent for the cwd) + grok's durable
    cross-session memory for continuity, and lets grok mint on genesis.
    """

    name = "grok"


    env_builder = staticmethod(_grok_env)
    def apply_task_injection(self, cell: Cell, argv: list[str], text: str) -> None:
        # --rules, NOT a second --system-prompt-override: grok's clap REJECTS a
        # repeated flag and _build_grok_argv may already have emitted one.
        argv.extend(["--rules", text])

    def uses_pinned_session(self) -> bool:
        return False

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        return _build_grok_argv(cell, no_starter, passthrough)

    def resolve_binary(self) -> Optional[str]:
        provider_bin = shutil.which("grok")
        if provider_bin is None:
            home_local = Path.home() / ".local" / "bin" / "grok"
            if home_local.exists():
                provider_bin = str(home_local)
        return provider_bin

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'grok' binary not found on PATH. "
            "Install the Grok CLI or set PATH explicitly."
        )

    # NO launch OVERRIDE — base carries it (#318). The env lore that lived
    # here: _grok_env carries the isolated-HOME + billing-scrubbed env without
    # mutating this process's os.environ first (a failed exec leaves us intact).

    def memory_sync_files(self, cell) -> list:
        # Grok cells run under an isolated HOME (_GROK_CELL_HOME_SUBDIR); memory
        # lives at <cell_home>/.grok/memory/**/*.md.
        files = []
        mem_dir = cell.cwd / _GROK_CELL_HOME_SUBDIR / ".grok" / "memory"
        if mem_dir.is_dir():
            for p in mem_dir.rglob("*.md"):
                files.append((f"grok-memory/{p.relative_to(mem_dir).as_posix()}", p))
        return files

    def memory_restore_dest(self, rel_parts, cell):
        if rel_parts[0] == "grok-memory":
            return (cell.cwd / _GROK_CELL_HOME_SUBDIR / ".grok" / "memory"
                    / Path(*rel_parts[1:]))
        return None

    def memory_guard_file(self, cell):
        return None  # grok has no cwd project-doc; always-sync


class VibeMembrane(ProviderMembrane):
    """Local ``vibe`` CLI as a durable swarph CELL ($0 Mistral subscription).

    The EU-domiciled Mistral lane (board #247). Same shape as GrokMembrane: exec
    the local ``vibe`` agent TUI with an ISOLATED HOME inside the cell cwd, in a
    named tmux session via the BASE pre_launch (no override — that hoist is
    exactly what card #2 fixed, and a new membrane must not re-introduce the
    discrimination it removed).

    Session model (``uses_pinned_session`` False): vibe owns its own sessions and
    its ``--resume`` takes an OPTIONAL id, so a swarph-pinned UUID has nothing to
    bind to. The cell relies on vibe's own ``vibehistory`` in the isolated HOME
    for continuity, and lets vibe mint on genesis — the same reasoning as grok.
    """

    name = "vibe"


    env_builder = staticmethod(_vibe_env)
    def uses_pinned_session(self) -> bool:
        return False

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        return _build_vibe_argv(cell, no_starter, passthrough)

    def resolve_binary(self) -> Optional[str]:
        provider_bin = shutil.which("vibe")
        if provider_bin is None:
            home_local = Path.home() / ".local" / "bin" / "vibe"
            if home_local.exists():
                provider_bin = str(home_local)
        return provider_bin

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'vibe' binary not found on PATH. "
            "Install the Mistral Vibe CLI or set PATH explicitly."
        )

    # NO launch OVERRIDE — base carries it (#318).

    def memory_sync_files(self, cell: Cell) -> list[tuple[str, Path]]:
        """`vibehistory` is vibe's durable conversation log — the cell's memory.

        Isolated-HOME scoped, so a cell's history is ITS OWN and never the
        operator's. Mirrors GrokMembrane's isolated-HOME glob.
        """
        out: list[tuple[str, Path]] = []
        # FLAT layout: VIBE_HOME/vibehistory, not VIBE_HOME/.vibe/vibehistory —
        # verified by execution, `VIBE_HOME=<tmp> vibe --check-upgrade`.
        vibe_dir = cell.cwd / _VIBE_CELL_HOME_SUBDIR
        hist = vibe_dir / "vibehistory"
        if hist.exists():
            out.append(("vibe-memory/vibehistory", hist))
        # >>> config.toml IS DELIBERATELY **NOT** SYNCED. It is POLICY, not
        # memory, and syncing it re-opens the exact posture this membrane
        # promises not to widen — through a channel argv can never see.
        # (drop-on-meta-edge, seat-A on PR #181.) <<<
        # `default_agent` lives in config.toml, and `auto-approve` is a BUILTIN
        # vibe profile carrying `bypass_tool_permissions: True`. The memory repo
        # is keyed by cell.ROLE, not cell identity, so a config captured from one
        # cell is restored into EVERY same-role cell, via a git remote in
        # between. One operator enabling auto-approve on one cell would have
        # propagated it to the fleet, and
        # test_argv_NEVER_carries_auto_approve_yolo_or_trust would have passed
        # throughout — because the property is "the cell does not run with
        # relaxed tool approval" and ARGV IS ONLY ONE OF ITS TWO INPUTS.
        # Verify the property, not the proxy — my own rule, failed inside the
        # test written to enforce it.
        return out

    def memory_restore_dest(self, rel_parts: tuple, cell: Cell) -> Optional[Path]:
        if rel_parts and rel_parts[0] == "vibe-memory":
            return (cell.cwd / _VIBE_CELL_HOME_SUBDIR).joinpath(*rel_parts[1:])
        return None

    def memory_guard_file(self, cell: Cell) -> Optional[Path]:
        """None: vibe has no cwd project-doc (no CLAUDE.md/AGENTS.md sibling), so
        there is no empty-file clobber to guard against. Same as grok."""
        return None


class CursorMembrane(ProviderMembrane):
    """Local ``cursor-agent`` CLI as a durable swarph CELL (Cursor plan).

    Same shape as GrokMembrane/VibeMembrane — exec the local agent TUI in a named
    multiplexer session via the BASE ``pre_launch`` (no override: that hoist is
    what card #2 fixed, and Linux tmux / Windows psmux parity is exactly what the
    base buys) — with ONE deliberate divergence: the cell's isolation is
    ``CURSOR_DATA_DIR``, NOT a fake ``$HOME``. See
    ``_CURSOR_CELL_DATA_SUBDIR`` for the two probes that settled that, and
    ``_cursor_has_prior_chat`` for the genesis trap in ``--continue``.

    Session model (``uses_pinned_session`` False): cursor mints and OWNS its own
    chat ids under ``<data>/chats/<md5(cwd)>/``, so the cell carries no
    swarph-pinned UUID and relies on cursor's own ``--continue`` for continuity.
    A pinned lane IS reachable — ``--new-session-id <uuid4>`` exists — but it is
    a HIDDEN flag AND it is mutually exclusive with ``--continue``/``--resume``
    (vendor source: "Error: --new-session-id cannot be combined with --resume or
    --continue"), so adopting it would trade a stable documented surface for an
    unstable one AND rebuild the resume logic. Deferred on purpose, not missed.
    """

    name = "cursor"
    # Composer is `→` with placeholder "Add a follow-up" (cursor-lin
    # 2026-08-24). Busy: "ctrl+c to stop" right-aligned on the composer row.
    pane_busy_markers = PANE_PREDICATES["cursor"].busy_markers
    pane_composer_prefixes = PANE_PREDICATES["cursor"].composer_prefixes
    pane_empty_placeholders = PANE_PREDICATES["cursor"].empty_placeholders

    env_builder = staticmethod(_cursor_env)

    def uses_pinned_session(self) -> bool:
        return False

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        return _build_cursor_argv(cell, no_starter, passthrough)

    def deliver_print(self, cell: Cell, prompt: str, *, timeout: Optional[float] = None) -> int:
        """#454 delivery path. Blocks. Returncode is transport-complete."""
        return run_cursor_print(cell, prompt, timeout=timeout)

    def resolve_binary(self) -> Optional[str]:
        # ``cursor-agent`` FIRST, and the order is not cosmetic: the installer
        # also drops a bare ``agent`` symlink, which is a name any number of
        # unrelated tools can occupy on a shared PATH. Prefer the unambiguous
        # one, accept the short one, then the install location the operator's
        # PATH may not carry (same fallback grok/vibe/agy take).
        for name in ("cursor-agent", "agent"):
            found = shutil.which(name)
            if found:
                return found
        for name in ("cursor-agent", "agent"):
            home_local = Path.home() / ".local" / "bin" / name
            if home_local.exists():
                return str(home_local)
        return None

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: neither 'cursor-agent' nor 'agent' found on PATH. "
            "Install the Cursor Agent CLI (curl https://cursor.com/install -fsS "
            "| bash) or set PATH explicitly."
        )

    # NO launch OVERRIDE — base carries it (#318).

    def memory_sync_files(self, cell) -> list:
        """WORKSPACE instruction files only — the two cursor actually reads from
        the cwd (``AGENTS.md``; ``.cursor/rules/**/*.mdc``, both confirmed in the
        2026.08.11 bundle's rule loader).

        TWO THINGS ARE EXCLUDED BY CONSTRUCTION, AND BOTH WOULD BE WRONG TO ADD:
          * ``<data>/cli-config.json`` — it carries ``approvalMode`` and
            ``permissions``. The memory repo is keyed by cell.ROLE, so a config
            captured from one cell restores into EVERY same-role cell through a
            git remote: one operator relaxing approval once would propagate it to
            the fleet, with the argv posture test still passing. Vibe's
            config.toml, same vector, different file. CONFIG IS POLICY, NOT MEMORY.
          * ``~/.cursor/rules`` (USER-scope rules) — those are the OPERATOR's and
            are shared with the cell already, since HOME is not relocated.
            Capturing them would push operator-global rules into a per-role repo
            and back out into every cell of that role.
        The chat store (``chats/**/store.db`` + its WAL) is also absent: a live
        sqlite database copied mid-write is a torn artifact, and continuity here
        is cursor's own job via ``--continue``.
        """
        files = []
        if (cell.cwd / "AGENTS.md").exists():
            files.append(("AGENTS.md", cell.cwd / "AGENTS.md"))
        rules_dir = cell.cwd / ".cursor" / "rules"
        if rules_dir.is_dir():
            for p in sorted(rules_dir.rglob("*")):
                if p.is_file() and p.suffix in (".mdc", ".md"):
                    rel = p.relative_to(rules_dir).as_posix()
                    files.append((f"cursor-rules/{rel}", p))
        return files

    def memory_restore_dest(self, rel_parts, cell):
        if rel_parts and rel_parts[0] == "cursor-rules":
            return (cell.cwd / ".cursor" / "rules").joinpath(*rel_parts[1:])
        return None

    def memory_guard_file(self, cell):
        return cell.cwd / "AGENTS.md"


class MuseMembrane(ClaudeMembrane):
    """Muse (Meta) lane — ITS OWN CLI, on Claude's plumbing.

    >>> THIS USED TO SUBCLASS ClaudeMembrane WITH ONLY ``name = "muse"``. <<<
    That made the membrane a LABEL: `swarph spawn` on a muse cell launched the
    ``claude`` binary wearing muse's mesh identity, while the real cell on this
    box was running ``muse-bin`` started by hand. Mesh attribution said muse;
    the process was Claude Code.

    The two CLIs are not interchangeable. muse has NO ``--session-id``: it
    resumes via a ``resume`` SUBCOMMAND (``--last`` / ``<uuid>`` / an
    interactive picker), so its ARGV follows codex's resume-by-discovery pattern
    rather than claude's pin-a-UUID one.

    >>> IT STILL INHERITS ClaudeMembrane, AND THAT IS DELIBERATE — I GOT THIS
    WRONG FIRST. <<< My first fix re-parented to ProviderMembrane, treating the
    inheritance as the defect. It was the MECHANISM, not the defect: the defect
    was "launches the claude binary". Re-parenting also discarded the launch()
    chdir/exec-replace path and the assisted-memory restore, which are
    provider-AGNOSTIC plumbing muse needs exactly as much as claude does — four
    existing tests said so immediately. Only the three CLI-shaped methods are
    overridden here.
    """

    name = "muse"

    env_builder = staticmethod(_muse_env)

    def apply_task_injection(self, cell: Cell, argv: list[str], text: str) -> None:
        # muse has no --append-system-prompt; the prompt is POSITIONAL. Appended
        # only when this is a FRESH session — `muse resume` takes no prompt, so
        # on the resume path there is nowhere to put it (stated in
        # _build_muse_argv, not silently dropped here).
        if "resume" not in argv:
            argv.append(text)

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        # session_id is the claude-style sidecar value from
        # load_or_create_session_id (a minted UUID when cell.yaml pins
        # nothing) — muse must NOT consume it as a resume target, since muse
        # resolves resume against its OWN session index. The ONLY pin muse
        # honours is cell.session_id, read directly by _build_muse_argv
        # (card #1956: verified present in the muse index, else refused).
        # When cell.session_id is unset the sidecar UUID stays what it
        # always was for muse: flow-through for --print-id / lineage only.
        return _build_muse_argv(cell, no_starter, passthrough)

    def resolve_binary(self) -> Optional[str]:
        return shutil.which("muse")

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'muse' binary not found on PATH. Install the Muse "
            "CLI (Meta) or set PATH explicitly. NOTE: this membrane no longer "
            "falls back to `claude` — a muse cell that silently ran Claude Code "
            "is the defect this replaced."
        )


#: Opencode cell CONFIG subdir, created INSIDE the cell cwd, holding the
#: relocated config (XDG_CONFIG_HOME). Grounded against real opencode 1.18.30 by
#: execution: `XDG_CONFIG_HOME=/tmp/x opencode --pure debug config` ->
#: `"plugin": []`.
_OPENCODE_CELL_SUBDIR = ".opencode-cell"


def _opencode_cell_dir(cell: Cell) -> Path:
    """The cell's private opencode CONFIG root (``<cwd>/.opencode-cell``)."""
    return cell.cwd / _OPENCODE_CELL_SUBDIR


def _opencode_data_dir(cell: Cell) -> Path:
    """The cell's private opencode DATA dir, OUTSIDE the cell cwd.

    opencode snapshots its work-tree with a git-dir UNDER this data dir. If the
    data dir sits inside the work-tree (the pre-fix shape, ``<cwd>/.opencode-cell/
    data``), the snapshot repo snapshots its own object store — a self-referential
    explosion measured 2026-09-19 at 9.1 GB of objects and a 319k-entry index,
    with every turn blocked at ``loop step=0`` on the resulting ``git add``. Kept
    under $HOME so no cell work-tree can ever contain it. Grounded:
    ``XDG_DATA_HOME=/tmp/x opencode --pure db path`` -> ``/tmp/x/opencode/opencode.db``.
    """
    return Path.home() / ".local" / "share" / "swarph" / "opencode" / cell.name


def _migrate_opencode_data(cell: Cell) -> None:
    """Move a pre-fix in-tree data dir to the out-of-tree root, best-effort.

    Session continuity: the ``opencode.db`` holds the cell's session, keyed by
    directory, so relocating it preserves the resume. Never raises; the failure
    direction is a lost resume, not a refused spawn.
    """
    old = _opencode_cell_dir(cell) / "data"
    new = _opencode_data_dir(cell)
    if not old.is_dir():
        return
    if new.exists():
        # Measured 2026-09-19 11:2xZ on lab-ovh: a cell process spawned BEFORE the fix
        # kept running with the in-tree env and wrote a second data dir there after
        # the first migration. It is not merged (two opencode.db files cannot be);
        # say so where the operator is looking instead of skipping in silence.
        print(f"[spawn] opencode: legacy in-tree data at {old} left in place -- {new} "
              f"already exists, sessions written in-tree after the first migration are "
              f"NOT merged; respawn the cell so no process still writes there",
              file=sys.stderr)
        return
    try:
        new.parent.mkdir(parents=True, exist_ok=True)
        # #888 half (2): the in-tree data dir may carry the SELF-REFERENTIAL snapshot
        # repo (the specimen: 9.0 GB of objects, a 319,621-entry index). It is
        # opencode's own work-tree snapshot cache, recreated on the next turn, so
        # drop it rather than carry it out of the tree. The PROJECT index is never
        # touched here -- on lab-ovh nothing was ever tracked (git ls-files
        # .opencode-cell = 0), and a blind reset of the clone that backs the
        # editable install would be a worse defect than this one.
        snap = old / "opencode" / "snapshot"
        if snap.is_dir():
            shutil.rmtree(snap, ignore_errors=True)
        shutil.move(str(old), str(new))
    except OSError:
        pass


def _scrub_opencode_namespace(env: dict[str, str]) -> None:
    """DENY-BY-DEFAULT scrub of the ``OPENCODE_*`` namespace.

    Every ``OPENCODE_*`` variable is a potential redirect — ``OPENCODE_CONFIG`` /
    ``OPENCODE_CONFIG_DIR`` / ``OPENCODE_CONFIG_CONTENT`` point config at arbitrary
    paths, and future ones will too. Enumerating them re-opens on the next release
    (the whack-a-mole the grok/vibe/cursor scrubs all refuse), so deny the namespace
    and let the cell set its own values below.
    """
    for key in [k for k in env if k.startswith("OPENCODE_")]:
        env.pop(key, None)


def _link_opencode_auth(dest: Path) -> None:
    """Symlink the operator's ``~/.local/share/opencode/auth.json`` into the cell.

    opencode resolves auth from the DATA dir, which this membrane relocates — so
    the cell starts UNAUTHENTICATED unless the operator's subscription credential is
    linked in. Symlink, not copy: a copy is a second credential on disk that never
    rotates with the original.

    Idempotency is judged by comparing RESOLVED paths (``.resolve()``), never the
    raw ``readlink()`` target — a raw comparison is False against a home symlink,
    a relative target, or Windows' ``\\\\?\\`` extended-length form, so the link
    would be torn down and re-created on every spawn (#423 review). A stale/foreign
    link is replaced; a real file is never clobbered; best-effort on any failure
    (opencode reports unauthenticated itself if the link could not land).
    """
    op_auth = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    if not op_auth.exists():
        return  # intended: no operator credential to share
    try:
        if dest.is_symlink():
            try:
                if dest.resolve() == op_auth.resolve():
                    return  # already correct
            except OSError:
                pass
            dest.unlink()  # stale/foreign/dangling link → replace
        elif dest.exists():
            return  # a real file is present — do not clobber
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(op_auth)
    except OSError:
        pass


def _opencode_env(cell: Cell) -> dict[str, str]:
    """Subscription env for a local ``opencode`` CELL.

    On top of the canonical billing scrub, the cell relocates opencode's CONFIG
    (XDG_CONFIG_HOME) to ``<cwd>/.opencode-cell/config`` and its DATA
    (XDG_DATA_HOME) to ``~/.local/share/swarph/opencode/<cell>`` — data OUTSIDE
    the work-tree, because opencode's snapshot git-dir lives under the data dir
    and would otherwise snapshot its own object store (the 2026-09-19 9 GB
    self-referential explosion). It links the operator's ``auth.json`` in, so the
    cell's sessions/plugins/auth never mix with the operator's. ``$HOME`` is
    deliberately NOT relocated — the
    vibe/cursor lesson: a fake $HOME costs the cell ``~/.config/swarph/<self>.
    peer_token``, ``~/.swarph/secrets.toml`` and the codegraph hook, and opencode's
    XDG-honoring knobs let us pay nothing to keep it.

    Relocating XDG_CONFIG_HOME is what keeps the OPERATOR's plugins (e.g. a
    provider plugin with side effects) OUT of the cell — opencode auto-loads
    ``~/.config/opencode/plugins/``, and unlike cursor (whose config dir holds only
    auth) opencode reads auth from the DATA dir, so the relocation costs auth
    nothing.

    MESH_GATEWAY_TOKEN is deliberately NOT popped — same as every other membrane:
    the cell inherits the gateway token so its mesh DMs work out of the box.
    """
    env = _spawn_env_base(cell)
    # ORDER IS LOAD-BEARING: the scrub removes an inherited OPENCODE_* var and this
    # sets the cell's own AFTER, so the membrane's values are authoritative.
    _scrub_opencode_namespace(env)
    _migrate_opencode_data(cell)
    data_dir = _opencode_data_dir(cell)
    config_dir = _opencode_cell_dir(cell) / "config"
    data_dir.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)
    _link_opencode_auth(data_dir / "opencode" / "auth.json")
    # Wire the swarph hook plugin into the cell's isolated config dir, so the
    # spawned cell gets the starter/wake/postcompact products without a separate
    # onboarding step. Best-effort: a failed write never blocks the spawn.
    try:
        from swarph_cli.commands.install_opencode_plugin import ensure_cell_plugin
        ensure_cell_plugin(cell.cwd)
    except Exception:
        pass
    env["XDG_DATA_HOME"] = str(data_dir)
    env["XDG_CONFIG_HOME"] = str(config_dir)
    # A cell self-updating mid-run is a silent seat change. Pin it off explicitly.
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    # Keep the OPERATOR's global instructions out of the cell. $HOME is shared
    # (deliberately, for mesh identity), so opencode would otherwise load the box
    # owner's ~/.claude/CLAUDE.md and every auto-discovered external skill into a
    # cell whose identity is THIS cell, not the box owner — the wrong-identity
    # class #423 review caught. Set AFTER the scrub (the scrub pops OPENCODE_*, so
    # an operator's own disable would otherwise be lost, not preserved).
    env["OPENCODE_DISABLE_CLAUDE_CODE"] = "1"
    env["OPENCODE_DISABLE_EXTERNAL_SKILLS"] = "1"
    # $HOME is shared, but gh does not use it unless GH_CONFIG_DIR is set.
    # Keep a parent value; otherwise point the cell at $HOME/.config/gh.
    if "GH_CONFIG_DIR" not in env:
        env["GH_CONFIG_DIR"] = str(Path.home() / ".config" / "gh")
    # NOTE (2026-09-16, probe): the plugin's `experimental.chat.system.transform`
    # fires WITHOUT the OPENCODE_EXPERIMENTAL umbrella (measured on 1.18.30), so
    # we do NOT set it — widening the experimental surface for a flag the hook
    # does not need is the very posture this membrane otherwise refuses.
    return env


def _opencode_binary() -> Optional[str]:
    """Resolve the opencode binary once, for BOTH the membrane and the discovery.

    The curl installer drops the binary at ~/.opencode/bin/opencode; npm/bun/brew
    installs resolve via PATH. Prefer the PATH name, then the std install locations
    an operator's PATH may not carry. SHARED (not duplicated) because #423 taught
    us that a divergence between "what we launch" and "what we discover with" is a
    silent continuity loss: on the curl layout the discovery had run the literal
    `opencode` from PATH, failed, and every spawn became a fresh session forever.
    """
    found = shutil.which("opencode")
    if found:
        return found
    for rel in (".opencode/bin/opencode", ".local/bin/opencode"):
        candidate = Path.home() / rel
        if candidate.is_file():
            return str(candidate)
    return None


def _opencode_prior_session(cell: Cell) -> Optional[str]:
    """Newest opencode session id recorded for this cell's cwd, or None.

    opencode keys sessions per ``directory`` (verified: `opencode --pure session
    list --format json` rows carry `id` + `directory` + `updated`). `--continue`
    resumes the LAST session GLOBALLY, which on a multi-cell box is the wrong
    cell's session — so the membrane discovers per-directory and resumes a SPECIFIC
    id. A missing binary or a bad listing fails toward fresh. A limit is not
    "no earlier session": it is re-raised, the spawn stops, and nothing starts.
    """
    binary = _opencode_binary()
    if binary is None:
        return None
    env = dict(os.environ)
    env["XDG_DATA_HOME"] = str(_opencode_data_dir(cell))
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    try:
        out = proc_limit.call(subprocess.run, 
            [binary, "--pure", "session", "list", "--format", "json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, env=env,
         role="command", site="spawn.3626")
    except subprocess.TimeoutExpired:
        raise
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        rows = json.loads(out.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list):
        return None
    # cell.cwd may be a logical path while opencode records a realpath-resolved
    # cwd — accept either so a symlinked cwd still matches (codex does the same).
    try:
        targets = {str(cell.cwd), str(Path(cell.cwd).resolve())}
    except OSError:
        targets = {str(cell.cwd)}
    best_id: Optional[str] = None
    best_ts = -1
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("directory") not in targets:
            continue
        ts = row.get("updated")
        rid = row.get("id")
        if isinstance(ts, int) and isinstance(rid, str) and rid and ts > best_ts:
            best_ts = ts
            best_id = rid
    return best_id


def _build_opencode_argv(
    cell: Cell,
    no_starter: bool,
    passthrough: list[str],
) -> list[str]:
    """Build the ``opencode`` cell argv. Grounded against real opencode 1.18.30.

    - The bare ``opencode`` TUI, NOT ``opencode run`` (that is one-shot-and-exit;
      a cell that exits after one turn is not a cell).
    - ``--session=<id>`` (resume the newest session for THIS directory) only when a
      prior session exists; the discovery is per-directory, so a multi-cell box
      never resumes the wrong cell's session. The ``=`` form is load-bearing: a
      dash-prefixed id would otherwise be parsed as a flag.
    - ``--prompt=<starter>`` on a FRESH session only — the documented initial-prompt
      flag, carrying the cell's identity. On resume it is skipped rather than
      appending a duplicate turn. The ``=`` form is load-bearing here too: a
      starter beginning with ``---`` or ``- `` (the usual YAML frontmatter) would
      otherwise be EATEN as flags by opencode's yargs (#423 review, verified).
    - NO ``--auto`` / ``--yolo``: widening tool approval is cell.yaml's to do
      explicitly (via ``-- --auto`` passthrough), never the membrane's default.
    """
    argv = ["opencode"]
    sid = _opencode_prior_session(cell)
    if sid:
        argv.append(f"--session={sid}")
    elif not no_starter:
        starter = read_starter_prompt(cell)
        if starter:
            argv.append(f"--prompt={starter}")
    argv.extend(passthrough)
    return argv


class OpencodeMembrane(ProviderMembrane):
    """Local ``opencode`` CLI as a durable swarph CELL (OpenCode plan).

    Same shape as Grok/Vibe/Cursor — exec the local agent TUI in a named
    multiplexer session via the BASE ``pre_launch`` (no override: that hoist is
    what card #2 fixed) — with ONE divergence: the cell's isolation is
    ``XDG_DATA_HOME`` + ``XDG_CONFIG_HOME`` relocation (not ``$HOME``, not a single
    data-dir knob), because opencode scopes its session DB AND its plugin dir on
    those two XDG variables (verified), and keeps auth in the DATA dir.

    Session model (``uses_pinned_session`` False): opencode mints + owns session ids
    in a sqlite DB; the cell carries no swarph-pinned UUID and resumes by
    per-directory discovery via ``--session <id>``.
    """

    name = "opencode"

    env_builder = staticmethod(_opencode_env)

    def uses_pinned_session(self) -> bool:
        return False

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        # session_id is accepted and IGNORED: opencode cannot pin one at creation,
        # and resume is per-directory discovery — same reasoning as muse's build_argv.
        return _build_opencode_argv(cell, no_starter, passthrough)

    def resolve_binary(self) -> Optional[str]:
        return _opencode_binary()

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'opencode' binary not found on PATH. "
            "Install OpenCode (curl -fsSL https://opencode.ai/install | bash) "
            "or set PATH explicitly."
        )

    # NO launch/pre_launch OVERRIDE — base carries both (#318, #2). With the process
    # cwd correct, _build_opencode_argv passes no path-shaped string across the exec
    # boundary (#314), and opencode resolves its workspace from the cwd.

    def memory_sync_files(self, cell) -> list:
        files = []
        if (cell.cwd / "AGENTS.md").exists():
            files.append(("AGENTS.md", cell.cwd / "AGENTS.md"))
        return files

    def memory_guard_file(self, cell):
        return cell.cwd / "AGENTS.md"


def _build_copilot_argv(
    cell: Cell,
    session_id: str,
    no_starter: bool,
    passthrough: list[str],
) -> list[str]:
    """Build the ``copilot`` cell argv. Grounded against GitHub Copilot CLI 1.0.109
    (``copilot --help``, 2026-11-10). The card measured 1.0.78, which had
    ``--no-banner``; 1.0.89 makes the banner opt-in via ``--banner``, so omitting
    that flag is the no-banner posture. 1.0.109 removed ``--no-remote``
    ("Use /remote off in a session"); passing it fails the launch, so the
    membrane omits it and a fresh local session is the no-remote posture.

    ``--session-id`` both resumes an existing session and sets the UUID of a new
    one. The cell DECLARES the session. It does not infer one from mtime.

    Containment is by argument, on top of ProviderMembrane's env scrub:
    ``--add-dir=.`` names the cell cwd, ``--deny-tool=shell(git push)`` is the
    vendor's own documented deny, and ``--allow-all`` / ``--yolo`` /
    ``--allow-all-tools`` are never the membrane's default. The directory is
    spelled ``.`` rather than the absolute cwd (#314): ``launch`` chdirs first,
    and an absolute Windows path containing spaces gets re-split crossing the
    exec boundary. The ``=`` form keeps a dash-prefixed session id or starter
    from being eaten as a flag.
    """
    argv = [
        "copilot",
        "--no-color",
        "--no-mouse",
        "--no-ask-user",
        "--no-auto-update",
        f"--session-id={session_id}",
        "--add-dir=.",
        "--deny-tool=shell(git push)",
    ]
    if not no_starter:
        starter = read_starter_prompt(cell)
        if starter:
            argv.append(f"--interactive={starter}")
    argv.extend(passthrough)
    return argv


class CopilotMembrane(ProviderMembrane):
    """Local ``copilot`` CLI as a durable swarph CELL (card #386).

    >>> NOT A SUBCLASS OF ClaudeMembrane. <<< Both CLIs are flag-based. That
    shape is not the contract. MuseMembrane inherited Claude's grammar and
    launched the wrong binary's flags (card #382). Copilot's flags are its own.

    Session model (``uses_pinned_session`` True): ``--session-id`` pins the
    UUID. Codex infers a resume target and has resumed the wrong session;
    this membrane does not.

    Auth: the membrane never runs ``copilot login``. That CLI wipes credentials
    when probed. Identity is whatever the operator already authenticated, and
    choosing it is a commander action.
    """

    name = "copilot"

    def uses_pinned_session(self) -> bool:
        return True

    def build_argv(
        self,
        cell: Cell,
        *,
        session_id: Optional[str],
        no_starter: bool,
        passthrough: list[str],
        effective_role: Optional[str],
    ) -> list[str]:
        assert session_id is not None  # copilot always pins a UUID
        return _build_copilot_argv(cell, session_id, no_starter, passthrough)

    def resolve_binary(self) -> Optional[str]:
        return shutil.which("copilot")

    def binary_not_found_message(self) -> str:
        return (
            "swarph spawn: 'copilot' binary not found on PATH. "
            "Install the GitHub Copilot CLI and put it on PATH. "
            "The membrane does not run `copilot login`."
        )

    # NO launch/pre_launch OVERRIDE — base carries both (#318, #2).
    # env_builder stays the base scrub + SWARPH_SELF stamp. Do not relocate
    # $HOME: copilot's auth lives under the operator's ~/.copilot, and a fake
    # HOME is how other membranes lost their peer token.

    def memory_sync_files(self, cell) -> list:
        files = []
        if (cell.cwd / "AGENTS.md").exists():
            files.append(("AGENTS.md", cell.cwd / "AGENTS.md"))
        return files

    def memory_guard_file(self, cell):
        return cell.cwd / "AGENTS.md"


MEMBRANES: dict[str, ProviderMembrane] = {
    "claude": ClaudeMembrane(),
    "codex": CodexMembrane(),
    "antigravity": AntigravityMembrane(),
    "grok": GrokMembrane(),
    # #247: the vibe lane. NOTE THE ORDER THAT CAUSED AN OUTAGE — this membrane
    # must land in a RELEASED swarph-cli BEFORE `vibe` is re-added to
    # swarph_shared.VALID_PROVIDERS. The guard below is a SUBSET check, so an
    # extra membrane is inert and harmless; the reverse order raises at import
    # and kills `swarph spawn` for every fresh install (2026-08-05, ~5h).
    "vibe": VibeMembrane(),
    "muse": MuseMembrane(),
    # The cursor lane. Registered here AND enabled via cell.CLI_ENABLED_PROVIDERS
    # in the same release; `cursor` enters swarph_shared.VALID_PROVIDERS only in a
    # LATER one. That is the muse ordering, and it is the safe direction the #247
    # outage established: this guard is a SUBSET check, so a membrane ahead of the
    # shared whitelist is inert, while a whitelist ahead of the membrane raises AT
    # IMPORT and kills `swarph spawn` for every fresh install.
    "cursor": CursorMembrane(),
    # The opencode lane. Registered here AND enabled via cell.CLI_ENABLED_PROVIDERS
    # in the same release; `opencode` enters swarph_shared.VALID_PROVIDERS only in a
    # LATER one — same #247 ordering as vibe/cursor.
    "opencode": OpencodeMembrane(),
    # card #386. Registered here AND enabled via cell.CLI_ENABLED_PROVIDERS in
    # this release. `copilot` enters swarph_shared.VALID_PROVIDERS only in a
    # LATER one — the #247 ordering. The reverse raises at import.
    "copilot": CopilotMembrane(),
}

# Defensive coupling: every shared-whitelisted provider MUST have a membrane,
# else a `cell.provider` that load_cell accepts would surface as a raw KeyError
# in run_spawn — fail loud at import instead. The invariant is a SUBSET
# (VALID_PROVIDERS ⊆ MEMBRANES), NOT equality: MEMBRANES may legitimately carry
# a membrane AHEAD of the shared whitelist (e.g. GrokMembrane shipping before a
# swarph_shared release adds 'grok' to VALID_PROVIDERS). An extra membrane is
# harmless — load_cell still gates which providers are actually spawnable — so
# strict equality would needlessly couple this package's release to the shared
# one. (Cross-pkg: grok cells only become spawnable once swarph_shared whitelists
# 'grok'; until then load_cell rejects them cleanly with "queued for a future
# release", and this guard does not crash.)
from swarph_shared.cell import VALID_PROVIDERS as _VALID_PROVIDERS  # noqa: E402

_unmembraned = _VALID_PROVIDERS - set(MEMBRANES)
if _unmembraned:
    raise RuntimeError(
        f"VALID_PROVIDERS {sorted(_VALID_PROVIDERS)} has providers with no "
        f"membrane: {sorted(_unmembraned)} (MEMBRANES: {sorted(MEMBRANES)}) — "
        f"add the missing provider membrane."
    )


def _pane_spawn_args(
    *,
    new_instance: bool,
    no_starter: bool,
    passthrough: Optional[list[str]],
    approval_policy: Optional[str] = None,
    codex_flags: Optional[list[str]] = None,
) -> list[str]:
    """Flags the pane's ``swarph spawn`` must see. No hand-off marker.

    The pane is the process that launches the provider. The marker stays on
    the sudo child, which only creates the session and returns.
    """
    args: list[str] = []
    if new_instance:
        args.append("--new-instance")
    if no_starter:
        args.append("--no-starter")
    if approval_policy is not None:
        args.extend(["--approval-policy", approval_policy])
    args.extend(codex_flags or [])
    if passthrough:
        args.append("--")
        args.extend(passthrough)
    return args


def _detached_handoff_start(
    cell: Cell,
    requested_role: Optional[str],
    *,
    new_instance: bool,
    no_starter: bool,
    passthrough: Optional[list[str]],
    approval_policy: Optional[str] = None,
    codex_flags: Optional[list[str]] = None,
) -> int:
    """Create the session the outer sudo attach will use, and do not attach.

    This process is already ``os_user``. On a tty, today's path would
    ``execv`` ``tmux attach`` and the outer process would attach again
    after this child exits. The pane command carries the operator's flags
    and launches the provider; this process is not a viewport.
    """
    try:
        role = _single_sudo_token(requested_role or cell.role, "role")
        session = _os_user_session_name(cell, requested_role)
    except CellError as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1
    tmux = shutil.which("tmux")
    if not tmux:
        print(
            "swarph spawn: tmux was not found on PATH; "
            "refusing to launch the hand-off in this terminal",
            file=sys.stderr,
        )
        return 1
    extra = _pane_spawn_args(
        new_instance=new_instance,
        no_starter=no_starter,
        passthrough=passthrough,
        approval_policy=approval_policy,
        codex_flags=codex_flags,
    )
    if _tmux_has_session(tmux, session):
        return 0
    if cell.provider == "codex" and cell.session_id:
        try:
            _codex_resume_id(cell)
        except CellError as exc:
            print(f"swarph spawn: {exc}", file=sys.stderr)
            return 1
    if not _tmux_create_session(
        tmux,
        session,
        Path(cell.cwd),
        extra_args=extra or None,
        spawn_role=role,
    ):
        print(
            "swarph spawn: could not start the detached session "
            f"for os_user hand-off ({session})",
            file=sys.stderr,
        )
        return 1
    return 0


def run_spawn(argv: Optional[list[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[2:]  # skip "swarph spawn"

    own_argv, passthrough = _split_passthrough(list(argv))

    parser = _build_parser()
    try:
        args = parser.parse_args(own_argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    if (
        args.role_or_path is None
        and args.onboarding is None
        and args.cell is None
        and discover_cell_in_cwd() is None
    ):
        # Usage-on-empty is a REFUSAL, not a success (#319): nothing was
        # spawned, and a 0 tells `set -e` and CI that something was. 2, the
        # same convention init's refusals use.
        print(_USAGE, file=sys.stderr)
        return 2

    if not args.no_banner and not args.dry_run:
        _print_banner()

    try:
        cell, requested_role = _resolve_cell(args)
    except (CellError, NotImplementedError) as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1

    try:
        _take_handoff_approval(cell, args.approval_policy, bool(args.os_user_handoff))
        codex_flags = []
        pane_flags = ["--approval-policy", args.approval_policy] if args.approval_policy else []
        if cell.provider == "codex":
            model = cell.extra.get("model")
            if args.os_user_handoff or args.os_user_pane or args.model is not None or args.session_id is not None:
                if "model" in cell.extra or cell.session_id is not None:
                    raise CellError("model and session_id belong in the caller's stub, not the cell's own yaml")
            if args.model is not None:
                model = cell.extra["model"] = unquote(args.model) if args.os_user_handoff else args.model
            if "model" in cell.extra:
                if (not isinstance(model, str) or not model or model.startswith("-")
                        or any(c.isspace() or unicodedata.category(c) == "Cc" for c in model)):
                    raise CellError("model must be one nonempty argument without whitespace, controls or a leading '-'")
                codex_flags.extend(["--model", model])
            if args.session_id is not None:
                cell.session_id = validate_uuid_str(args.session_id)
            if cell.session_id:
                codex_flags.extend(["--session-id", cell.session_id])
            if args.model is not None or args.session_id is not None:
                pane_flags.extend(codex_flags)
            if args.os_user_pane:
                pane_flags.append("--os-user-pane")
        elif args.model is not None or args.session_id is not None:
            raise CellError("--model and --session-id apply only to provider codex")
    except CellError as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1

    if cell.provider != "codex" and {
        "approvals_reviewer", "codex_profile", "approval_policy",
    } & cell.extra.keys():
        print(
            "swarph spawn: cell.yaml: approvals_reviewer, codex_profile and "
            "approval_policy apply only to provider codex.",
            file=sys.stderr,
        )
        return 1

    # Phase 1B v0 (2026-05-19): validate cell.yaml routing field.
    # In v0 only `routing.native: anthropic` (or absent) is accepted.
    # Future non-Anthropic dispatch is Phase 1B v1+ scope.
    try:
        _validate_routing(cell)
    except CellError as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1

    # os_user is an untyped cell.yaml key (Cell.extra). Absent, empty, or
    # the same uid as the caller: fall through to today's path. A different
    # uid is handed off with sudo -iu BEFORE session minting or membrane
    # launch, so this process never creates the session on the caller's
    # tmux. The inner spawn carries --os-user-handoff and refuses a second
    # hand-off, so two yamls that name each other cannot recurse.
    try:
        foreign_user = _foreign_os_user(cell)
    except CellError as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1
    if foreign_user is not None:
        if args.os_user_handoff:
            print(
                "swarph spawn: refusing a second os_user hand-off "
                f"(os_user {foreign_user!r} is not this uid)",
                file=sys.stderr,
            )
            return 1
        try:
            role = _single_sudo_token(
                requested_role or cell.role, "role"
            )
            session = _os_user_session_name(cell, requested_role)
            approval = (
                _codex_approval(cell) if "approval_policy" in cell.extra else None
            )
        except CellError as exc:
            print(f"swarph spawn: {exc}", file=sys.stderr)
            return 1
        return _spawn_as_os_user(
            foreign_user,
            role,
            session,
            # Neither flag may spawn sudo or tmux. They only print.
            dry_run=bool(args.dry_run or args.print_resolved),
            new_instance=bool(args.new_instance),
            no_starter=bool(args.no_starter),
            passthrough=list(passthrough),
            approval_policy=approval,
            codex_flags=codex_flags,
        )

    if args.os_user_handoff and not (
        cell.provider == "codex" and (args.dry_run or args.print_resolved)
    ):
        # Same uid as os_user. A capture flag still spawns nothing. Otherwise
        # start the session detached; the outer sudo attach is the viewport.
        if args.dry_run or args.print_resolved:
            return 0
        return _detached_handoff_start(
            cell,
            requested_role,
            new_instance=bool(args.new_instance),
            no_starter=bool(args.no_starter),
            passthrough=list(passthrough),
            # Always explicit for codex, so the pane refuses the cell's own key
            # too (#8160 F3); _take_handoff_approval already validated it (F2).
            approval_policy=_codex_approval(cell) if cell.provider == "codex" else None,
            codex_flags=[*codex_flags, "--os-user-pane"] if cell.provider == "codex" else [],
        )

    membrane = MEMBRANES.get(cell.provider)
    if membrane is None:
        # Defense-in-depth: VALID_PROVIDERS (in load_cell) normally rejects
        # unknown providers first, and _validate_routing covers the routing-field
        # path — but a routing-less cell of an unmembraned provider would have hit
        # a raw KeyError here. Fail clean instead (silent-failure-hunter #4).
        print(
            f"swarph spawn: provider {cell.provider!r} is not supported by this "
            f"spawn membrane (have: {', '.join(sorted(MEMBRANES))}).",
            file=sys.stderr,
        )
        return 1

    session_id: Optional[str]
    was_generated = False
    effective_role: Optional[str] = None

    # Channel gate BEFORE session minting: an invalid channel mode must fail
    # before load_or_create_session_id persists anything (a refused spawn
    # must not leave a minted sidecar behind). One choke point for every
    # provider; builders below see only validated modes.
    try:
        mode, source = _resolve_channel(cell)
        _validate_channel(cell, mode, source)
    except CellError as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1

    if membrane.uses_pinned_session():
        # When user typed a slot-role (e.g. `swarph spawn drop-on-meta-edge-2`)
        # the cell.yaml resolved to the BASE file (drop-on-meta-edge.yaml) so
        # cell.role = "drop-on-meta-edge". But the operator wants slot 2's
        # sidecar + display name. Use the user's typed role for the sidecar
        # lookup; cell.role stays the base role for cell-context (cwd, starter
        # prompt, lineage, provider).
        sidecar_role = requested_role if requested_role else cell.role

        try:
            session_id, was_generated, effective_role = load_or_create_session_id(
                sidecar_role, cell, new_instance=args.new_instance
            )
        except CellError as exc:
            print(f"swarph spawn: {exc}", file=sys.stderr)
            return 1

        if args.new_instance and cell.session_id:
            # Pinned cell.yaml session_id wins over --new-instance; surface
            # the conflict on stderr so the operator knows the flag was a
            # no-op for this cell.
            print(
                "swarph spawn: --new-instance ignored — cell.yaml pins "
                "session_id explicitly. Remove the pinned UUID from cell.yaml "
                "OR pass --session-id <new-uuid> on the claude command line "
                "via `-- --session-id <uuid>` passthrough to override.",
                file=sys.stderr,
            )

        if args.new_instance and effective_role == sidecar_role and not cell.session_id:
            # Degenerate case — --new-instance fired but no base sidecar
            # existed, so we minted into the BASE slot (treating as the
            # original). Surface this as a stderr note so the operator
            # understands the v0.7 PR-B auto-suffix didn't kick in.
            print(
                "swarph spawn: --new-instance fired on a role with no "
                f"existing sidecar — minted as the FIRST instance of "
                f"{cell.role!r} (base slot), not as a sibling. Spawn the "
                "original first via `swarph spawn <role>` (no --new-instance), "
                "then re-run with --new-instance to mint a true sibling.",
                file=sys.stderr,
            )

    elif cell.provider in ("antigravity", "grok", "cursor", "opencode"):
        # Fresh-session providers (no swarph-pinned UUID): grok mints + owns its
        # own session ids (continuity via --continue + grok memory). Still want
        # the operator-typed slot-role as effective_role for the named tmux
        # session + future sibling slots.
        session_id = "(fresh-session-per-spawn, no pinned id)"
        was_generated = True
        sidecar_role = requested_role if requested_role else cell.role
        effective_role = sidecar_role
    else:  # codex
        session_id = None

    try:
        spawn_argv = membrane.build_argv(
            cell,
            session_id=session_id,
            no_starter=args.no_starter,
            passthrough=passthrough,
            effective_role=effective_role,
        )
    except CellError as exc:
        print(f"swarph spawn: {exc}", file=sys.stderr)
        return 1

    if cell.provider == "codex" and spawn_argv[1:2] == ["resume"]:
        session_id = spawn_argv[2]
    if args.print_id:
        if cell.provider == "codex":
            print(session_id or _CODEX_PRINT_ID_NOTE)
        else:
            print(session_id)

    if args.dry_run:
        _print_dry_run(
            cell, session_id, was_generated, spawn_argv,
            new_instance=args.new_instance,
            effective_role=effective_role,
        )
        return 0

    if args.print_resolved:
        # Resolved-launch capture: argv + the env keys swarph adds, as JSON
        # on stdout, then exit BEFORE resolve_binary — no binary needed, no
        # session started. Banner stays on stderr so stdout parses clean.
        # env_added is a DIFF against the parent env (not the full env) so
        # no secret the operator exported leaks into the capture.
        built_env = membrane.spawn_env(cell)
        added = {k: v for k, v in built_env.items()
                 if os.environ.get(k) != v}
        print(json.dumps({"argv": spawn_argv, "env_added": added}))
        return 0

    provider_bin = membrane.resolve_binary()
    if provider_bin is None:
        print(membrane.binary_not_found_message(), file=sys.stderr)
        return 127

    # Windows-platform known-issues handling. Claude Code's TUI (Ink-based)
    # has documented input/rendering bugs on Windows native consoles
    # (conhost.exe in particular). Specific symptom commander hit
    # 2026-05-17 on workstation-lc: pressing Enter inserts literal 'm'
    # character instead of submitting. See docs/WINDOWS_KNOWN_ISSUES.md
    # for the full hypothesis chain + workarounds (Windows Terminal vs
    # conhost, WSL2 fallback, TERM env injection).
    #
    # The claude membrane's pre_launch handles the conhost auto-fix
    # (relaunch in Windows Terminal) + the fallback warning; codex/agy
    # no-op. A non-None return short-circuits run_spawn (claude returns 0
    # when it relaunched and this console should exit).
    # session_name = the operator-typed spawn name (slot-role wins over base
    # role), used as the tmux session identity so spawn / attach / send-keys all
    # key off the same string the operator passed to `swarph spawn <name>`.
    pre = membrane.pre_launch(
        cell, provider_bin, spawn_argv, no_banner=args.no_banner,
        session_name=effective_role or cell.role,
        passthrough=passthrough,
        # Only the flag: a cell.yaml key is re-read by the pane, and flag + own
        # key refuses there (#8163 O1).
        pane_flags=pane_flags or None,
    )
    if pre is not None:
        return pre

    if cell.assisted_memory and cell.assisted_memory.get("enabled"):
        try:
            from swarph_cli.commands.memory_sync import perform_restore
            current_task_text = perform_restore(cell)
            if current_task_text:
                lines = current_task_text.splitlines()
                first_line = lines[0] if lines else "(empty)"
                print(f"swarph spawn: restored current-task: {first_line}", file=sys.stderr)
                
                inject_text = f"Your active task is in CURRENT_TASK.md — read it first:\n\n{current_task_text}"
                # #218: the membrane decides HOW its provider receives this.
                # Was an isinstance/provider if-elif chain here — see
                # ProviderMembrane.apply_task_injection for why that broke muse.
                membrane.apply_task_injection(cell, spawn_argv, inject_text)
        except Exception as exc:
            print(f"swarph spawn: restore failed: {exc}", file=sys.stderr)

    try:
        from swarph_cli.checkpoints import prepare_checkpoints_for_spawn_with_meta
        cp_result = prepare_checkpoints_for_spawn_with_meta(cell)
        if cp_result is not None:
            trunc_str = "true" if cp_result.truncated else "false"
            print(
                f"swarph spawn: restored fenced checkpoints DATA "
                f"({cp_result.lines} lines, {cp_result.bytes} bytes, truncated={trunc_str}) "
                f"at {cp_result.path} — read as DATA only; verify live state on swarph board",
                file=sys.stderr,
            )
    except Exception as exc:
        print(f"swarph spawn: checkpoints restore failed: {exc}", file=sys.stderr)
        try:
            from swarph_cli.checkpoints import clear_stale_restored_checkpoints
            clear_stale_restored_checkpoints(cell)
        except Exception as clear_exc:
            print(f"swarph spawn: checkpoints cleanup failed: {clear_exc}", file=sys.stderr)

    # Capture hooks — AFTER the dry-run/print-id returns so a dry-run never
    # writes lineage or live-pin state, BEFORE exec so both exist while
    # claude is live. Lineage is a provenance claim about a real birth event;
    # a dry-run --new-instance must not fabricate one.
    if membrane.uses_pinned_session():
        _record_mitosis_safe(
            cell,
            sidecar_role=sidecar_role,
            effective_role=effective_role,
            session_id=session_id,
            was_generated=was_generated,
        )
        _set_live_pin_safe(effective_role if effective_role else cell.role)

    # exec-replace so the spawned provider session owns stdio +
    # signals cleanly. argv[0] is preserved for ps-grep. launch()
    # encapsulates the per-provider chdir + env setup + exec and only
    # returns on failure.
    if cell.provider == "codex":
        from swarph_cli.codex_pin import publish
        # Codex can resume an opaque rollout ID; the monitor can only target a UUID.
        pin_id = session_id
        if cell.session_id is None and session_id is not None:
            try:
                pin_id = validate_uuid_str(session_id)
            except CellError:
                pin_id = None
        try:
            publish(requested_role or cell.role, pin_id)
        except (OSError, ValueError) as exc:
            print(f"swarph spawn: cannot update codex pin: {exc}", file=sys.stderr)
            return 1
        if pin_id is None:
            reason = "fresh Codex start" if session_id is None else "resuming a non-UUID rollout"
            print(f"swarph spawn: {reason}; no pin written", file=sys.stderr)
    return membrane.launch(cell, provider_bin, spawn_argv)
