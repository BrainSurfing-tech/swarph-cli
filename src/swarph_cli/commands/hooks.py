"""``swarph hooks`` — Claude Code hooks installer (T1: merge core only).

This module ships the PURE settings.json merge primitives that wire
Claude Code hooks into ``~/.claude/settings.json`` as installable
content. Hooks become installable artifacts (shell scripts wired into
event handlers) WITHOUT a swarph-cli version bump per hook — the
installer reads bundled hook content and merges it into the user's
settings, the same way ``watchdog --install-service`` installs systemd
units as bundled data.

Claude Code's settings.json hook shape::

    {
      "hooks": {
        "StopFailure": [
          { "matcher": "",
            "hooks": [ { "type": "command",
                         "command": "~/.swarph/hooks/cell-resilience.sh" } ] }
        ],
        "PostToolUse": [ ... ]
      }
    }

``hooks`` maps an EVENT name → a list of entries; each entry has a
``matcher`` (string; ``""`` = match-all) and a ``hooks`` list of
``{type, command}`` actions.

T1 SCOPE: ``_load_settings`` / ``_save_settings`` / ``_merge_hook`` /
``_unmerge_hook`` only. No CLI command, no argparse — those land in a
later task. The merge functions are pure (mutate-and-return a dict) so
the eventual CLI layer is a thin read → merge → atomic-write wrapper.

Atomic-write discipline mirrors ``watchdog.py``: write a temp file in
the SAME directory, then ``os.replace`` onto the target (atomic rename
on POSIX) so a crash mid-write never leaves a truncated settings.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from swarph_cli import identity
from swarph_cli import __version__ as _SWARPH_CLI_VERSION
import swarph_cli.proc_limit as proc_limit

# Placeholder substituted at install time into generated scripts (#830).
_BUNDLE_VERSION_PLACEHOLDER = "__SWARPH_CLI_VERSION__"
_BUNDLE_VERSION_RE = re.compile(
    r"^#\s*swarph-cli-bundle-version:\s*(\S+)\s*$", re.MULTILINE
)

# --------------------------------------------------------------------------- #
# HookBundle model (T2)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class HookBinding:
    """One event/matcher wiring for a hook script.

    A single script may be bound to MULTIPLE (event, matcher) pairs — e.g.
    ``cell-resilience`` listens on both ``StopFailure`` and ``Stop`` with
    ``matcher == ""`` (match-all).
    """

    event: str  # "StopFailure" | "Stop" | ...
    matcher: str  # e.g. "Bash" or "" (= all)


@dataclass(frozen=True)
class HookBundle:
    """An installable hook: one script + its event/matcher bindings.

    ``script_body`` is carried INLINE (no package-data plumbing in v1) so the
    installer can write it under ``~/.swarph/hooks/<script_name>`` and then
    ``_merge_hook`` each binding into settings.json pointing at that path.

    ``handler_events`` (#830): events the RUNNING handler must advertise before
    install writes bindings. Empty = no capability check (legacy bundles).
    """

    name: str
    description: str
    publisher: str  # "swarph-builtin" for bundled
    trust: str  # "builtin" | "local"
    script_name: str  # filename under ~/.swarph/hooks/, e.g. "cell-resilience.sh"
    script_body: str  # full shell-script content (inline)
    bindings: tuple  # tuple[HookBinding, ...]
    handler_events: tuple = ()  # events the late-bound handler must support (#830)


# The bundled cell-resilience script. POSIX sh. Observational only: it
# records WHY a session went idle (failure vs normal completion) into the
# watchdog's state home so a wake-on-throttle loop can read it. It MUST NOT
# fail the session — every path exits 0, and jq is optional.
_CELL_RESILIENCE_SH = r"""#!/bin/sh
# cell-resilience.sh — swarph bundled Claude Code hook (StopFailure/Stop).
#
# Reads the hook stdin JSON and records WHY the session just went idle into
#   $XDG_STATE_HOME/swarph/idle_since.json   (default ~/.local/state/swarph/)
# as {"session","reason","hook_event","ts"}, with "error" for recognized
# Claude Code error identifiers. Rate limits keep the watchdog's "throttle"
# reason; other recognized StopFailure errors keep their own identifier.
# Observational: never blocks, always exits 0. Without jq, retain the validated
# JSON string literals from the flat hook payload rather than unescaping them.

STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/swarph"
mkdir -p "$STATE_DIR" 2>/dev/null || true

PAYLOAD=$(cat 2>/dev/null)
TS=$(date +%s 2>/dev/null || echo 0)

if command -v jq >/dev/null 2>&1; then
    HAS_JQ=1
    SESSION_JSON=$(printf '%s' "$PAYLOAD" | jq -c '.session_id | strings // ""' 2>/dev/null)
    EVENT_JSON=$(printf '%s' "$PAYLOAD" | jq -c '.hook_event_name | strings // ""' 2>/dev/null)
    ERROR=$(printf '%s' "$PAYLOAD" | jq -r '[.error, .error_type] | map(strings | select(length > 0)) | first // ""' 2>/dev/null)
else
    HAS_JQ=0
    _JSON_STRING='"([^"\\[:cntrl:]]|\\(["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
    _JSON_SCALAR="$_JSON_STRING|true|false|null|-?(0|[1-9][0-9]*)([.][0-9]+)?([eE][-+]?[0-9]+)?"
    _extract_literal() {
        # shortcut: scan only top-level scalar fields; use jq for nested payloads.
        printf '%s\n' "$PAYLOAD" | tr '\n' ' ' | LC_ALL=C sed -nE "
:field
s@^[[:space:]]*\{[[:space:]]*\"$1\"[[:space:]]*:[[:space:]]*($_JSON_STRING)[[:space:]]*[,}].*@\1@p
t done
s@^[[:space:]]*\{[[:space:]]*${_JSON_STRING}[[:space:]]*:[[:space:]]*($_JSON_SCALAR)[[:space:]]*,@{@
t field
:done
"
    }
    SESSION_JSON=$(_extract_literal session_id)
    EVENT_JSON=$(_extract_literal hook_event_name)
    ERROR=$(_extract_literal error)
    if [ -z "$ERROR" ] || [ "$ERROR" = '""' ]; then
        ERROR=$(_extract_literal error_type)
    fi
    ERROR=${ERROR#\"}
    ERROR=${ERROR%\"}
fi
SESSION_JSON=${SESSION_JSON:-'""'}
EVENT_JSON=${EVENT_JSON:-'""'}

REASON="normal"
if [ "$EVENT_JSON" = '"StopFailure"' ] || [ "$ERROR" = "rate_limit" ]; then
    REASON="throttle"
fi

# Persist only documented identifiers, never arbitrary strings or error_details.
RECORDED_ERROR=""
case "$ERROR" in
    rate_limit|authentication_failed|oauth_org_not_allowed|account_on_hold|billing_error|\
    invalid_request|model_not_found|server_error|max_output_tokens|cloud_credential_error|unknown)
        RECORDED_ERROR="$ERROR"
        if [ "$EVENT_JSON" = '"StopFailure"' ] && [ "$ERROR" != "rate_limit" ]; then
            REASON="$ERROR"
        fi
        ;;
esac

if [ "$HAS_JQ" = 1 ]; then
    MARKER=$(jq -nc --arg reason "$REASON" --arg error "$RECORDED_ERROR" \
        --argjson session "$SESSION_JSON" --argjson event "$EVENT_JSON" --argjson ts "$TS" \
        '{session:$session, reason:$reason, hook_event:$event, ts:$ts} +
         (if $error == "" then {} else {error:$error} end)' 2>/dev/null) || exit 0
else
    ERROR_FIELD=""
    if [ -n "$RECORDED_ERROR" ]; then
        ERROR_FIELD=",\"error\":\"$RECORDED_ERROR\""
    fi
    MARKER=$(printf '{"session":%s,"reason":"%s","hook_event":%s,"ts":%s%s}' \
        "$SESSION_JSON" "$REASON" "$EVENT_JSON" "$TS" "$ERROR_FIELD")
fi
printf '%s\n' "$MARKER" 2>/dev/null > "$STATE_DIR/idle_since.json" || true

exit 0
"""


# The bundled activity-marker script (#2). Delegates path resolution to
# `swarph hooks touch-activity` (same resolver the watchdog uses → no drift). It
# spawns swarph per tool call; the touch is best-effort and MUST NOT fail the turn
# (every path exits 0). Latency: one swarph startup per tool call ≈ 200ms (measured
# 2026-07-13). Correct baseline; a shell fast-path throttle (skip the spawn when the
# marker is already fresh, fall through to the correct resolve otherwise) is a clean
# follow-up if droplet's validation finds the per-call cost too high (spec §4).
_GH_IDENTITY_ROUTER_SH = r"""#!/bin/sh
# gh-identity-router.sh — swarph bundled Claude Code hook (#397).
# Rewrites `gh ...` into `export GH_TOKEN=$(gh auth token --user <login>); gh ...`,
# with the
# login resolved from THIS cell's SWARPH_SELF. Denies loudly when the cell is unmapped.
#
# A THIN WRAPPER on purpose: the resolver must REFUSE rather than fall back, and a
# refusal path written in inline shell is the one nobody tests. The Python side has
# the tests; this file must stay boring enough to read in one glance.
#
# >>> NOTE THE ABSENCE OF `|| true`. <<< Every other bundled hook ends with one
# because a telemetry hook must never block work. This one is a CREDENTIAL CONTROL:
# if it cannot run, the correct outcome is that the `gh` call does not silently
# proceed under the ambient account. Swallowing its failure would reinstate exactly
# the fallback the card forbids.
#
# Card #1340: a hook PATH that cannot see `swarph` used to exit 127. Claude Code
# blocks a PreToolUse call only on exit 2 or a deny, so that miss let `gh` run as
# the ambient account. Resolve an absolute path, or exit 2 and say why.
swarph_bin=$(command -v swarph 2>/dev/null)
if [ -z "$swarph_bin" ]; then
  echo "swarph gh-identity-router (#1340): swarph is not on PATH. Refusing this tool call so gh cannot run as the ambient account." >&2
  exit 2
fi
exec "$swarph_bin" gh-route hook
"""


_ACTIVITY_MARKER_SH = r"""#!/bin/sh
# activity-marker.sh — swarph bundled Claude Code hook (#2).
# Touches THIS cell's watchdog liveness marker so a long autonomous turn (many tool
# calls, no turn-end) stays fresh and the watchdog doesn't false-stall a working
# session into an A1 wake. Never blocks: always exit 0.
swarph hooks touch-activity >/dev/null 2>&1 || true
exit 0
"""


# The bundled codegraph hook (cards #194 + #825). Thin wrapper around
# `swarph codegraph-hook` so heuristics stay unit-testable.
#
# #825, retired 2026-09-26: UserPromptSubmit / Stop / StopFailure are not
# installed. The audit showed the prompt side did not steer tool choice
# (3 codegraph calls in 1,206 displays). PostToolUse/Bash is the binding
# that stays. install_hook drops the retired events for this command so a
# later `swarph hooks add` cannot put them back.
_CODEGRAPH_ON_GREP_SH = r"""#!/bin/sh
# codegraph-on-grep.sh — swarph bundled Claude Code hook (#194 + #825).
# swarph-cli-bundle-version: __SWARPH_CLI_VERSION__
#
# PostToolUse/Bash: annotate code greps. UserPromptSubmit, Stop, and
# StopFailure are not bound (card #825, retired 2026-09-26).
# #830: version stamp is substituted at install time — hooks list compares it to
# the running swarph --version so a binding/code skew is reportable.
exec swarph codegraph-hook "$@"
"""

BUILTIN_HOOKS: dict = {
    "codegraph-on-grep": HookBundle(
        name="codegraph-on-grep",
        description=(
            "On PostToolUse/Bash (code grep), queries the gateway's structural "
            "codegraph and injects symbol-level answers. Never blocks. Reports "
            "an unavailable index LOUDLY rather than as 'no matches'."
        ),
        publisher="swarph-builtin",
        trust="builtin",
        script_name="codegraph-on-grep.sh",
        script_body=_CODEGRAPH_ON_GREP_SH,
        bindings=(
            HookBinding("PostToolUse", "Bash"),
        ),
        handler_events=(
            "PostToolUse",
        ),
    ),
    "cell-resilience": HookBundle(
        name="cell-resilience",
        description=(
            "Records why a Claude Code session went idle (failure vs normal) "
            "into $XDG_STATE_HOME/swarph/idle_since.json for the watchdog's "
            "wake-on-throttle loop."
        ),
        publisher="swarph-builtin",
        trust="builtin",
        script_name="cell-resilience.sh",
        script_body=_CELL_RESILIENCE_SH,
        bindings=(
            HookBinding("StopFailure", ""),
            HookBinding("Stop", ""),
        ),
    ),
    "gh-identity-router": HookBundle(
        name="gh-identity-router",
        description=(
            "Injects GH_TOKEN per `gh` invocation, resolved from THIS cell's mesh "
            "identity (SWARPH_SELF) via ~/.config/swarph/gh-identities.json. NEVER "
            "runs `gh auth switch` (global to the box) and NEVER falls back to the "
            "active account — an unmapped cell is DENIED, loudly (#397)."
        ),
        publisher="swarph-builtin",
        trust="builtin",
        script_name="gh-identity-router.sh",
        script_body=_GH_IDENTITY_ROUTER_SH,
        bindings=(
            HookBinding("PreToolUse", "Bash"),
        ),
    ),
    "activity-marker": HookBundle(
        name="activity-marker",
        description=(
            "Touches this cell's watchdog liveness marker on every tool call "
            "(PreToolUse) + turn-end (Stop/StopFailure), so a long autonomous turn "
            "stays fresh and the watchdog doesn't false-stall a working session (#2)."
        ),
        publisher="swarph-builtin",
        trust="builtin",
        script_name="activity-marker.sh",
        script_body=_ACTIVITY_MARKER_SH,
        bindings=(
            HookBinding("PreToolUse", ""),   # every tool call — the long-turn fix
            HookBinding("Stop", ""),
            HookBinding("StopFailure", ""),
        ),
    ),
}


# The curated set a fresh cell should start with — the recommended bundled
# hooks ``swarph hooks init`` installs in one shot. cell-resilience is the
# push-side throttle detector; gh-identity-router (#397) is the PreToolUse
# gh identity hook. Add future builtins here, not at call sites.
RECOMMENDED_HOOKS: tuple = ("cell-resilience", "gh-identity-router")


def touch_activity(argv: list[str] | None = None) -> int:
    """`swarph hooks touch-activity` — touch THIS cell's watchdog liveness marker (#2).

    Bound (via the ``activity-marker`` bundle) to PreToolUse + Stop + StopFailure, so a
    long autonomous turn (many tool calls, no turn-end) keeps the marker fresh and the
    watchdog doesn't false-stall → A1-wake a working session.

    Resolves the marker path with the SAME resolver the watchdog uses
    (`_resolve_activity_marker_path`, keyed off the cwd's cell.yaml) → hook and watchdog
    agree BY CONSTRUCTION; a mis-resolved marker would make a dead cell look alive, which
    is worse than no fix (spec §3). cwd is per-cell-reliable even when SWARPH_CELL is
    contaminated on a shared-user box (#20).

    Env fallback prefers ``$SWARPH_SELF`` (#360's canonical identity var) over the older
    ``$SWARPH_CELL`` — reading only ``SWARPH_CELL`` silently misidentified a cell that had
    correctly set ``SWARPH_SELF`` (#402). If NEITHER is set and cell.yaml discovery also
    fails, the fallback is the sentinel ``"unidentified-cell"``, never a real peer's name
    — defaulting to `"lab"` meant an unresolvable cell's marker silently wrote under
    lab-ovh's own name instead of announcing that identity couldn't be determined.

    BEST-EFFORT: never raises, ALWAYS returns 0 — a liveness hook must not fail a turn.
    """
    try:
        from swarph_cli.cell import discover_cell_in_cwd, load_cell
        from swarph_cli.commands.watchdog import _resolve_activity_marker_path

        role = identity.or_sentinel()
        cell_marker = None
        cell_path = discover_cell_in_cwd()
        if cell_path is not None:
            try:
                cell = load_cell(cell_path)
                if cell.role:
                    role = cell.role
                cell_marker = (cell.extra or {}).get("activity_marker_path")
            except Exception:
                pass  # malformed cell.yaml → fall back to the env-derived role above

        marker = _resolve_activity_marker_path(role, None, cell_marker)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except Exception:
        pass  # unwritable path / any error: never fail the turn
    return 0


def resolve_builtin(name: str) -> HookBundle:
    """Return the bundled :class:`HookBundle` named ``name``.

    Raises ``ValueError`` (with the list of available builtin names) for an
    unknown name so the caller surfaces what IS installable. Local-path and
    published resolution are out of scope here (T3/T4).
    """
    try:
        return BUILTIN_HOOKS[name]
    except KeyError:
        available = ", ".join(sorted(BUILTIN_HOOKS))
        raise ValueError(
            f"unknown builtin hook {name!r}; available builtin hooks: {available}"
        ) from None


def _load_settings(path) -> dict:
    """Load settings.json, returning ``{}`` for a not-yet-existing file.

    * Missing file → ``{}`` — a settings.json that doesn't exist yet is a
      fine empty starting point for the installer.
    * Present but CORRUPT JSON → raise ``ValueError`` (with the path in the
      message). We MUST NOT silently return ``{}`` here: a later
      ``_save_settings`` would then overwrite the user's real-but-unparseable
      settings with our merged-onto-empty result, silently destroying their
      config. Surfacing the error protects them — the caller stops and the
      user fixes (or we back up) the broken file first.
    * Present but VALID-yet-NON-OBJECT JSON (``[]``, ``null``, ``5``, ``"x"`` —
      e.g. a truncated/fragment file) → raise ``ValueError`` too. Same
      fail-closed reasoning: a non-dict can't be merged onto (it would crash
      ``_merge_hook``'s ``setdefault``), and silently treating it as ``{}``
      would overwrite the user's real file. The contract is "never silently
      overwrite a user's real settings file."
    * Valid OBJECT → the parsed dict.
    """
    p = Path(path).expanduser()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"settings.json at {p} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(
            f"settings.json at {p} is not a JSON object (got "
            f"{type(data).__name__}); refusing to merge onto a non-object "
            f"settings file"
        )
    return data


def _save_settings(path, obj) -> None:
    """Atomically write ``obj`` as JSON to ``path``.

    Creates parent dirs as needed. Writes to a NamedTemporaryFile in the
    same directory (so ``os.replace`` is a same-filesystem atomic rename),
    json.dump with ``indent=2``, flushes + fsyncs, then replaces the target.
    Mirrors watchdog.py's atomic-write discipline: a crash mid-write leaves
    either the old complete file or the new complete file, never a truncated
    one.
    """
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(obj, fp, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_name, p)
    except BaseException:
        # Clean up the temp file on any failure so we don't leak it.
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _command_variants_for(command: str) -> frozenset:
    """The canonical command plus the legacy form of THE SAME path.

    Derived from the command string itself so the merge/unmerge helpers stay
    pure functions of their argument — they never learn about bundles or
    hooks_home. On POSIX the two coincide and this is a one-element set, so
    nothing changes on the platform carrying today's traffic.
    """
    return frozenset({command, command.replace("/", "\\"), command.replace("\\", "/")})


def _merge_hook(settings: dict, event: str, matcher: str, command: str) -> dict:
    """Merge one ``{event, matcher, command}`` hook into ``settings``.

    Mutate-and-return. Idempotent: dedups on ``command`` within the
    matching-matcher entry so re-running the installer never stacks
    duplicate actions. Preserves every other top-level key, every other
    event, and every other matcher-entry untouched.
    """
    hooks = settings.setdefault("hooks", {})
    event_list = hooks.setdefault(event, [])

    action = {"type": "command", "command": command}

    for entry in event_list:
        if entry.get("matcher", "") == matcher:
            actions = entry.setdefault("hooks", [])
            # Dedup on command — idempotent re-install. #216: also drop any
            # LEGACY-form entry for the same script, so re-installing MIGRATES
            # it instead of leaving two bindings that both fire.
            _known = _command_variants_for(command)
            actions[:] = [a for a in actions if a.get("command") not in _known]
            actions.append(action)
            return settings

    # No entry for this matcher yet — append a fresh one.
    event_list.append({"matcher": matcher, "hooks": [action]})
    return settings


def _unmerge_hook(settings: dict, event: str, matcher: str, command: str) -> dict:
    """Reverse of ``_merge_hook``. Mutate-and-return, idempotent.

    No-op (never raises) when the hooks key, the event, the matcher, or the
    command is absent. Removes the matching action; prunes the entry when its
    ``hooks`` list becomes empty; prunes the event key when its list becomes
    empty. Preserves all siblings (other events, matchers, commands, and
    top-level keys).
    """
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return settings
    event_list = hooks.get(event)
    if not isinstance(event_list, list):
        return settings

    for entry in event_list:
        if entry.get("matcher", "") == matcher:
            actions = entry.get("hooks", [])
            # #216 review (Copilot): remove EVERY variant this bundle may be
            # installed under, not just the canonical one. A Windows cell that
            # ran `hooks add` before the forward-slash fix has a BACKSLASH entry
            # here; matching only the canonical form would leave it orphaned
            # forever while reporting success.
            _drop = _command_variants_for(command)
            entry["hooks"] = [
                a for a in actions if a.get("command") not in _drop
            ]
            if not entry["hooks"]:
                event_list.remove(entry)
            break

    if not event_list:
        del hooks[event]

    return settings


def _drop_command_outside_bindings(settings: dict, commands, bundle: HookBundle) -> dict:
    """Remove this bundle's command strings from undeclared event/matcher pairs.

    ``_merge_hook`` only adds. A binding deleted from the bundle would
    otherwise survive the next install, which is how the retired codegraph
    prompt-side events came back (card #825). ``commands`` is the install
    ladder (canonical plus older Windows forms). Other commands on those
    events are left alone.
    """
    keep = {(b.event, b.matcher) for b in bundle.bindings}
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return settings
    drop = {v for c in commands for v in _command_variants_for(c)}
    for event, entries in list(hooks.items()):
        if not isinstance(entries, list):
            continue
        removed = False
        for entry in list(entries):
            # A string (or anything else) in an unrelated event is not a
            # group. Skip it. _unmerge_hook would call .get on it (#825).
            if not isinstance(entry, dict):
                continue
            acts = entry.get("hooks")
            if not isinstance(acts, list) or (event, entry.get("matcher", "")) in keep:
                continue
            kept = [
                a for a in acts
                if not (isinstance(a, dict) and a.get("command") in drop)
            ]
            # Never rewrite a group that did not hold this command. An empty
            # hooks list and a matcher-only group stay as they were.
            if len(kept) == len(acts):
                continue
            entry["hooks"] = kept
            if not kept:
                entries.remove(entry)
                removed = True
        if removed and not entries:
            del hooks[event]
    return settings


# --------------------------------------------------------------------------- #
# Local-bundle resolver (T3)
# --------------------------------------------------------------------------- #


_DEFAULT_HOOKS_HOME = "~/.swarph/hooks"
_DEFAULT_SETTINGS_PATH = "~/.claude/settings.json"


def resolve_local(path) -> HookBundle:
    """Resolve a LOCAL hook bundle directory into a :class:`HookBundle`.

    ``path`` is a directory containing:
      * ``hook.json`` — manifest ``{"name","description","script_name",
        "bindings":[{"event","matcher"},...]}``
      * the script file named by ``script_name``.

    The returned bundle is tagged ``trust="local"`` and ``publisher=
    f"local:{path}"`` so the installer knows to REQUIRE confirmation before
    writing (vs. builtins which are trusted). ``script_body`` is read inline
    from the script file, mirroring the builtin bundles.

    Raises ``FileNotFoundError`` with a clear message when ``hook.json`` or
    the named script file is missing.
    """
    d = Path(path).expanduser()
    manifest_path = d / "hook.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"local hook bundle missing manifest: {manifest_path} not found"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"hook.json at {manifest_path} is not valid JSON: {exc}") from exc

    script_name = manifest["script_name"]
    script_path = d / script_name
    if not script_path.is_file():
        raise FileNotFoundError(
            f"local hook bundle missing script: {script_path} "
            f"(referenced by hook.json script_name={script_name!r})"
        )
    script_body = script_path.read_text(encoding="utf-8")

    bindings = tuple(
        HookBinding(event=b["event"], matcher=b.get("matcher", ""))
        for b in manifest.get("bindings", [])
    )

    return HookBundle(
        name=manifest["name"],
        description=manifest.get("description", ""),
        publisher=f"local:{d}",
        trust="local",
        script_name=script_name,
        script_body=script_body,
        bindings=bindings,
    )


# --------------------------------------------------------------------------- #
# Install (T3)
# --------------------------------------------------------------------------- #


def _stamp_script_body(script_body: str) -> str:
    """Substitute the install-time swarph-cli version into a generated script."""
    return script_body.replace(_BUNDLE_VERSION_PLACEHOLDER, _SWARPH_CLI_VERSION)


def _read_script_bundle_version(script_path: Path) -> str | None:
    """Parse ``# swarph-cli-bundle-version: X`` from an installed script, if any."""
    try:
        text = script_path.read_text(encoding="utf-8")
    except OSError:
        return None
    m = _BUNDLE_VERSION_RE.search(text)
    return m.group(1) if m else None


def _probe_path_handler_events() -> frozenset | None:
    """Ask PATH's ``swarph codegraph-hook --supported-events`` (#830).

    Same late-bound name the generated script ``exec``s. An in-process import
    cannot see install-vs-PATH skew — measured on lab-ovh after #408. Returns
    ``None`` when the probe cannot run; empty frozenset when the handler
    answers with no lines (old binary that ignores the flag and prints nothing).

    Empty is NOT "handler was asked and supports nothing" as distinct evidence:
    an old handler silently ignores the unknown flag, reads stdin, finds no
    tool_input, and exits 0 with blank stdout — #830's own silent-success defect
    answering this probe. That empty, a genuine empty advertise, and a failed
    probe (``None`` → treated as empty below) all fail the gate closed; the
    operator message names the likely cause. Do not read empty as a successful
    negotiation.
    """
    try:
        proc = proc_limit.call(subprocess.run, 
            ["swarph", "codegraph-hook", "--supported-events"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            stdin=subprocess.DEVNULL,
         role="command", site="hooks.682")
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return frozenset(
        ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()
    )


def _handler_missing_events(required: tuple) -> tuple[frozenset, frozenset]:
    """Return (advertised, missing) via PATH probe — not an in-process import.

    Bundles with empty ``handler_events`` skip this gate. A failed probe is
    treated as advertising nothing so install fails closed.
    """
    advertised = _probe_path_handler_events()
    if advertised is None:
        return frozenset(), frozenset(required)
    return advertised, frozenset(required) - advertised


def install_hook(
    bundle: HookBundle,
    *,
    settings_path=_DEFAULT_SETTINGS_PATH,
    hooks_home=_DEFAULT_HOOKS_HOME,
    assume_yes: bool = False,
    out=print,
) -> int:
    """Install ``bundle``: write its script + merge every binding into settings.

    Steps (with a show-before-write preview):

      1. Resolve the absolute installed-script path
         (``hooks_home/script_name`` expanded + absolute) — this is the
         command string written into settings.
      2. ``out(...)`` a preview: the script body (head) and a human-readable
         per-binding summary of what will be added (event / matcher / command).
      3. For ``trust != "builtin"`` (local bundles) REQUIRE confirmation. When
         ``assume_yes`` is False, prompt via ``input()`` and ABORT — writing
         NOTHING (no script, no settings) and returning non-zero — on anything
         but an affirmative ("y"/"yes"). Builtins proceed without a prompt.
      4. ``_load_settings`` → ``_merge_hook`` each binding into an in-memory
         merged dict. This happens BEFORE any disk write so a load/merge
         failure (corrupt or non-object settings.json, permission error)
         aborts with NOTHING written — all-or-nothing, no orphaned script.
      5. Write the script to ``hooks_home`` (mkdir -p, chmod 0755), then
         ``_save_settings`` the merged dict. If the save fails after the
         script write, best-effort remove the just-written script so a
         save-failure also leaves no orphan.
      6. ``out`` the activation caveat (open ``/hooks`` once or restart —
         Claude Code can't hot-load a hook into a running session).

    Returns 0 on success, non-zero on abort. A load/merge failure (e.g. a
    non-object settings.json) propagates as ``ValueError`` — the caller (CLI
    layer) surfaces it; nothing is written.
    """
    hooks_home_p = Path(hooks_home).expanduser()
    script_dst = (hooks_home_p / bundle.script_name).resolve()

    # >>> REFUSE BEFORE WRITING A BINDING THAT CANNOT FIRE. <<< On win32 with no
    # Git-for-Windows bash, the only thing left on PATH is System32\bash.exe — the WSL
    # launcher, a different filesystem where this script does not exist. Installing
    # anyway produces a hook that fires on every matching tool call and fails from
    # inside a filesystem the operator is not thinking about. A refusal naming the
    # remedy is the more useful output, and it is the branch real Windows boxes without
    # Git actually take. (drop, reviewing #250.)
    if sys.platform == "win32" and _find_windows_bash() is None:
        out(f"cannot install {bundle.name}: no Git-for-Windows bash found.")
        out("  Looked for: " + ", ".join(_WIN_BASH_CANDIDATES))
        out("  A hook installed now would run under System32\\bash.exe (WSL), a")
        out("  different filesystem where the hook script does not exist.")
        out("  Install Git for Windows, then re-run — nothing was written.")
        return 1

    # #830: refuse bindings PATH's handler cannot advertise. Probe out of
    # process (same ``swarph`` name the script will exec) — an in-process
    # import is inert against install/PATH skew. Code must land before or
    # with bindings, never after.
    if bundle.handler_events:
        advertised, missing = _handler_missing_events(bundle.handler_events)
        if missing:
            out(f"cannot install {bundle.name}: PATH's swarph codegraph-hook "
                f"does not advertise events {sorted(missing)}.")
            out(f"  handler advertises: {sorted(advertised) or '(none)'}")
            out("  Upgrade the swarph on PATH so the handler supports these "
                "events, then re-run — nothing was written (#830).")
            return 1

    command = _hook_command_path(script_dst)
    stamped_body = _stamp_script_body(bundle.script_body)

    # ---- show-before-write preview ----
    out(f"hook: {bundle.name}  (trust={bundle.trust}, publisher={bundle.publisher})")
    if bundle.description:
        out(f"  {bundle.description}")
    out(f"script → {script_dst}")
    body_lines = stamped_body.splitlines()
    head = body_lines[:12]
    out("  --- script (head) ---")
    for line in head:
        out(f"  | {line}")
    if len(body_lines) > len(head):
        out(f"  | ... ({len(body_lines) - len(head)} more lines)")
    out("  will add these bindings to settings:")
    for b in bundle.bindings:
        matcher_disp = b.matcher if b.matcher else "(all)"
        out(f"    - event={b.event}  matcher={matcher_disp}  command={command}")

    # ---- confirmation gate for non-builtin (local) bundles ----
    if bundle.trust != "builtin" and not assume_yes:
        try:
            answer = input(f"install local hook '{bundle.name}'? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            out("aborted — nothing written.")
            return 1

    # ---- load + merge FIRST (all-or-nothing) ----
    # Compute the final merged settings in memory BEFORE touching disk. If
    # _load_settings raises (corrupt or non-object settings.json, perm error),
    # we abort here having written NOTHING — no orphaned script.
    settings = _load_settings(settings_path)
    for b in bundle.bindings:
        settings = _merge_hook(settings, b.event, b.matcher, command)
    # Drop this command from every event/matcher pair the bundle no longer declares.
    # Otherwise a retired binding (codegraph UserPromptSubmit/Stop, #825)
    # stays forever, and the next add puts it back if it was removed by hand.
    settings = _drop_command_outside_bindings(
        settings, _installed_command_variants(bundle, hooks_home), bundle)

    # ---- write the script (version-stamped), then atomic-save settings ----
    hooks_home_p.mkdir(parents=True, exist_ok=True)
    # A POSIX shell script's interpreter line and backslash continuations
    # must stay LF even when the installer itself is native Windows Python.
    script_dst.write_text(stamped_body, encoding="utf-8", newline="\n")
    os.chmod(script_dst, 0o755)
    try:
        _save_settings(settings_path, settings)
    except BaseException:
        # Save failed AFTER the script write — best-effort remove the orphan
        # so a save-failure also leaves nothing behind.
        try:
            script_dst.unlink()
        except OSError:
            pass
        raise

    out("installed — open /hooks once or restart to activate")
    return 0


# --------------------------------------------------------------------------- #
# Recommended-set installer (T5): swarph hooks init
# --------------------------------------------------------------------------- #


def _print_router_doctor(out) -> int:
    """Run ``gh-route doctor`` and send its stdout and stderr through ``out``."""
    import contextlib
    import io

    from swarph_cli.commands import gh_route

    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = gh_route.run_doctor()
    text = (stdout.getvalue() + stderr.getvalue()).strip()
    if text:
        for line in text.splitlines():
            out(line)
    return rc


def init_hooks(
    *,
    settings_path=_DEFAULT_SETTINGS_PATH,
    hooks_home=_DEFAULT_HOOKS_HOME,
    assume_yes: bool = False,
    out=print,
) -> int:
    """Install the recommended bundled set (:data:`RECOMMENDED_HOOKS`).

    For each recommended builtin name, ``install_hook(resolve_builtin(name),
    ...)``. Idempotent — re-running installs nothing new because ``_merge_hook``
    dedups on command, so a second ``init`` leaves each binding's ``hooks[]``
    untouched. Builtins are trusted, so no per-hook prompt fires regardless of
    ``assume_yes`` (it's threaded through anyway for symmetry / future local
    recommendations).

    Returns 0 when every install succeeded, non-zero if any returned non-zero
    (the worst rc is propagated). Emits one summary line at the end.

    Card #1340: ``gh-route doctor`` runs first. Its result is printed. A non-zero
    doctor means the router would refuse a cell on this box, so the router is
    not installed. The rest of the recommended set still is.
    """
    rc = 0
    names = list(RECOMMENDED_HOOKS)
    doctor_rc = _print_router_doctor(out)
    if doctor_rc != 0 and "gh-identity-router" in names:
        out("hooks init: gh-route doctor refused, so gh-identity-router was not installed")
        names = [name for name in names if name != "gh-identity-router"]
    for name in names:
        bundle = resolve_builtin(name)
        one = install_hook(
            bundle,
            settings_path=settings_path,
            hooks_home=hooks_home,
            assume_yes=assume_yes,
            out=out,
        )
        if one != 0 and rc == 0:
            rc = one

    names = ", ".join(names)
    status = "all installed" if rc == 0 else "completed with errors"
    out(
        f"hooks init: recommended set [{names}] {status} "
        f"— open /hooks once or restart to activate"
    )
    return rc


# --------------------------------------------------------------------------- #
# Uninstall + list (T4)
# --------------------------------------------------------------------------- #


def _hook_command_path(path) -> str:
    """The installed script path AS A HOOK COMMAND STRING — bash-safe on win32.

    >>> CLAUDE CODE RUNS HOOK COMMANDS THROUGH BASH, WHERE BACKSLASH IS AN
    ESCAPE CHARACTER. <<< ``str(WindowsPath)`` yields ``C:\\Users\\x\\.swarph\\hooks\\
    cell-resilience.sh``; bash consumes each backslash and the path COLLAPSES to
    ``C:Usersx.swarphhookscell-resilience.sh``, which cannot exist. Every hook a
    Windows cell installs fails this way, silently, at every fire.

    REPORTED AND VERIFIED ON METAL by razorpeter (win32 reference box,
    2026-08-11, swarph-cli 0.42.5): both the activity-marker and cell-resilience
    hooks failed with `No such file or directory`; rewriting the same paths with
    forward slashes made both exit 0 and cell-resilience write idle_since.json.
    bash on Windows resolves forward-slash absolute paths fine, drive letter
    included.

    ONE HELPER, TWO CALLERS, AND THAT IS THE POINT: install writes this string
    and uninstall/list MATCH ON IT. If the two constructions ever diverge,
    uninstall stops finding what install wrote and silently removes nothing —
    so the fix cannot be applied at one site only. The invariant is asserted in
    tests, not just stated here.

    >>> AND A FORWARD-SLASH PATH ALONE IS STILL NOT A COMMAND ON WINDOWS. <<<
    REPORTED AND MEASURED ON METAL by cursor-win (2026-08-18): Claude Code does
    not always exec a hook command through bash there. A PATH-ONLY command goes to
    Windows ShellExecute, which resolves the ``.sh`` FILE ASSOCIATION — on that box
    the IDE. Measured:

        Antigravity.exe "C:\\Users\\...\\.swarph\\hooks\\activity-marker.sh"

    activity-marker binds ``PreToolUse`` with matcher ``""``, so it fires on EVERY
    TOOL CALL — and every tool call launched the IDE. The file association was the
    symptom; the installer writing a bare path is the defect. Official Claude
    plugins already write ``bash "…/hook.sh"``.

    So win32 now emits an explicit interpreter: ``"<bash>" "<forward/slash/path>"``.

    >>> WHICH bash MATTERS, AND THE OBVIOUS ONE IS WRONG. <<< ``bash`` on PATH is
    ``C:\\WINDOWS\\system32\\bash.exe`` — the WSL launcher, a different filesystem
    where the script does not exist. And ``git-bash.exe`` spawns a mintty WINDOW
    rather than running inline. Git's ``bin/bash.exe`` is the one that behaves.
    """
    script = _hook_script_path(path)
    if sys.platform != "win32":
        return script
    return f'"{_windows_hook_bash()}" "{script}"'


def _hook_script_path(path) -> str:
    """Just the SCRIPT path, bash-safe — no interpreter, no quoting.

    Split out from _hook_command_path when the win32 command grew an explicit
    interpreter (cursor-win, 2026-08-18). The forward-slash property is still a
    real invariant and still worth asserting on its own — bash consumes
    backslashes, so a Windows path must be converted no matter what precedes it
    — but it is now a property of one COMPONENT rather than of the whole string.
    Keeping both lets the #216 tests keep testing what they were written to test.
    """
    return str(path).replace("\\", "/") if sys.platform == "win32" else str(path)


#: Git-for-Windows bash, in preference order. NOT System32\bash.exe (WSL: different
#: filesystem, the script is not there) and NOT git-bash.exe (spawns a mintty window
#: instead of running inline). cursor-win measured both failure modes on metal.
#: Git for Windows ships TWO bashes and BOTH run a script correctly:
#:   Git/bin/bash.exe      — the launcher cursor-win measured on the reference laptop
#:   Git/usr/bin/bash.exe  — the MSYS2 bash the GitHub Windows runner resolves to
#: >>> THE FIRST VERSION LISTED ONLY bin/ AND CI FOUND usr/bin/bash.EXE, so the
#: resolver fell through to shutil.which. Hardcoding ONE box's layout is the same
#: error as reasoning about a platform you do not have. <<< Preference order is
#: cursor-win's measurement first, then the runner's.
_WIN_BASH_CANDIDATES = (
    r"C:/Program Files/Git/bin/bash.exe",
    r"C:/Program Files/Git/usr/bin/bash.exe",
    r"C:/Program Files (x86)/Git/bin/bash.exe",
    r"C:/Program Files (x86)/Git/usr/bin/bash.exe",
    r"C:/Git/bin/bash.exe",
    r"C:/Git/usr/bin/bash.exe",
)


def _find_windows_bash():
    """A bash that can actually run a hook script on win32, or ``None``.

    >>> THE PREVIOUS VERSION'S LAST RESORT WAS THE BUG IT WAS GUARDING AGAINST. <<<
    It refused ``shutil.which("bash")`` when that resolved into System32 — correctly,
    since System32\\bash.exe is the WSL launcher and lives on a different filesystem
    where the hook script does not exist — and then fell through to ``return "bash"``,
    which Windows resolves to EXACTLY THAT LAUNCHER. The guard rejected a path and the
    fallback re-selected it by name.

    The docstring claimed the bare name "fails LOUDLY at fire time rather than
    launching an IDE". Found false by drop reviewing #250: it does not fail loudly, it
    silently starts WSL and reports a missing file from inside a filesystem the
    operator was never thinking about. I had reasoned about the branch I wrote and
    stated a conclusion about the branch I did not — the prediction is deleted rather
    than re-argued.

    Returning ``None`` makes "there is no usable bash here" a REPRESENTABLE ANSWER
    instead of a wrong one. What each caller does with it differs, and that difference
    is the whole point — see ``_windows_hook_bash`` and ``install_hook``.
    """
    for cand in _WIN_BASH_CANDIDATES:
        if Path(cand).exists():
            return cand
    try:
        found = shutil.which("bash")
    except Exception:
        # shutil.which consults os.environ["PATHEXT"]/NeedCurrentDirectoryForExePath
        # on win32; under a patched sys.platform (tests) that machinery is absent.
        # A lookup failure must never take down hook installation.
        found = None
    if found and "system32" not in found.replace("\\", "/").lower():
        return found.replace("\\", "/")
    return None


def _windows_hook_bash() -> str:
    """The interpreter used to BUILD A COMMAND STRING — never a claim that it works.

    >>> UNRESOLVABLE STILL YIELDS A STRING HERE, AND THAT IS DELIBERATE. <<< This
    function feeds ``_hook_command_path``, which feeds ``_installed_command_variants``,
    which is how uninstall and list FIND EXISTING ENTRIES. Raising or refusing here
    would mean a box whose Git install was removed after installing hooks could no
    longer REMOVE them — the fix would strand the operator harder than the bug.

    So the refusal belongs at the verb that CREATES a broken binding (install), not at
    the ones that clean it up. Fail closed on the write, fail open on the read.
    """
    return _find_windows_bash() or "bash"


def _installed_command_variants(bundle: HookBundle, hooks_home) -> tuple:
    """Every command string this bundle may ALREADY be installed under.

    >>> THE MIGRATION HOLE THE FORWARD-SLASH FIX OPENED. <<< Every Windows cell
    that ran ``hooks add`` before this change has BACKSLASH commands sitting in
    its settings.json. Match only the new canonical form and uninstall/list
    silently miss them: the entry is ORPHANED FOREVER while the command reports
    success — a dead hook binding nobody can remove and nothing reports.

    That is strictly worse than the bug being fixed, which at least fails loudly
    at hook-fire time. Found in review by Copilot on PR #216; I had made install
    and uninstall agree GOING FORWARD and never asked what was already on disk.

    Canonical form FIRST (it is what install now writes); older forms are appended
    only when they actually differ, so POSIX — where they are identical — gets
    exactly one candidate and no behaviour change at all.

    >>> AND NOW THERE ARE THREE GENERATIONS, NOT TWO. <<< cursor-win's bash-wrapper
    fix (2026-08-18) creates the SAME hole a second time: every Windows cell that
    installed between the forward-slash fix and the wrapper fix has a BARE
    FORWARD-SLASH command on disk. Matching only the newest form orphans those
    exactly as matching only forward-slash would have orphaned the backslash ones.

    The lesson from #216 is written in this function's own existence, so the fix is
    to EXTEND the ladder rather than replace its top rung:

        gen 3  "<bash.exe>" "C:/Users/.../hook.sh"    <- current canonical
        gen 2  C:/Users/.../hook.sh                   <- forward-slash, bare
        gen 1  C:\\Users\\...\\hook.sh                  <- backslash, original

    POSIX collapses all three to one string, so it gets a single candidate and no
    behaviour change — the same property the two-generation version had.

    >>> HAND-ROLLED WORKAROUNDS ARE NOT A GENERATION. <<< workstation-lc asked
    (2026-08-18) whether its own ``.cmd`` shim should become a fourth rung. It should
    not: this ladder tracks what the INSTALLER wrote, and a matcher for a string no
    installer ever emitted is a stub that passes every test and matches nothing on the
    one box it exists for. If a workaround ever spreads, the fix is the EXACT command
    string from a real settings.json, not a guess at its shape.
    """
    resolved = (Path(hooks_home).expanduser() / bundle.script_name).resolve()
    canonical = _hook_command_path(resolved)
    forward_bare = str(resolved).replace("\\", "/")
    backslash = str(resolved)
    out = []
    for cand in (canonical, forward_bare, backslash):
        if cand not in out:
            out.append(cand)
    return tuple(out)


def _installed_command(bundle: HookBundle, hooks_home) -> str:
    """The absolute installed-script path written into settings for ``bundle``.

    SAME construction ``install_hook`` uses, so unmerge/list match what install
    merged: ``(hooks_home/script_name).expanduser().resolve()`` as a string.
    """
    return _hook_command_path((Path(hooks_home).expanduser() / bundle.script_name).resolve())


def uninstall_hook(
    bundle: HookBundle,
    *,
    settings_path=_DEFAULT_SETTINGS_PATH,
    hooks_home=_DEFAULT_HOOKS_HOME,
    remove_script: bool = True,
    out=print,
) -> int:
    """Inverse of :func:`install_hook` — strip every binding + drop the script.

    For each binding, ``_unmerge_hook`` the resolved installed-script command
    (matching what install merged) out of settings, then atomically save. When
    ``remove_script`` and the script exists under ``hooks_home``, delete it
    (best-effort; errors swallowed). Idempotent: removing a not-installed hook
    is a no-op — never raises, returns 0.
    """
    # >>> THE LADDER IS REACHED HERE, NOT MERELY DEFINED. <<< _installed_command
    # returns the CURRENT canonical string only, so a cell that installed under an
    # older generation kept its binding while this reported success. Reproduced on
    # metal by workstation-lc, 2026-08-18; _installed_command_variants had existed
    # for exactly this and had ZERO production callers. `_command_variants_for`
    # inside _unmerge_hook only varies SLASH DIRECTION — it cannot cross the
    # interpreter-prefix boundary, so it does not cover this on its own.
    commands = _installed_command_variants(bundle, hooks_home)

    settings = _load_settings(settings_path)
    for b in bundle.bindings:
        for command in commands:
            settings = _unmerge_hook(settings, b.event, b.matcher, command)
    _save_settings(settings_path, settings)

    if remove_script:
        script = Path(hooks_home).expanduser() / bundle.script_name
        if script.exists():
            try:
                script.unlink()
            except OSError:
                pass

    out(f"removed {bundle.name} — open /hooks once or restart to deactivate")
    return 0


def _event_binding_present(
    settings: dict, command: str, binding: HookBinding,
) -> bool:
    """True when one specific event/matcher carries our command."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    event_list = hooks.get(binding.event)
    if not isinstance(event_list, list):
        return False
    _known = _command_variants_for(command)
    for entry in event_list:
        if entry.get("matcher", "") != binding.matcher:
            continue
        return any(a.get("command") in _known for a in entry.get("hooks", []))
    return False


def binding_coverage(
    settings: dict, command: str, bundle: HookBundle,
) -> tuple[list[str], list[str]]:
    """Return (present_events, missing_events) for ``bundle``'s bindings (#825).

    A PostToolUse-only install of codegraph-on-grep used to report as plain
    ``available`` (not installed) while still firing 400 times — the steering
    half unbound and invisible. Coverage makes PARTIAL legible.
    """
    present, missing = [], []
    for b in bundle.bindings:
        label = b.event if not b.matcher else f"{b.event}:{b.matcher}"
        if _event_binding_present(settings, command, b):
            present.append(label)
        else:
            missing.append(label)
    return present, missing


def _is_installed(settings: dict, command: str, bundle: HookBundle) -> bool:
    """True when ALL of ``bundle``'s bindings' commands are present in settings."""
    present, missing = binding_coverage(settings, command, bundle)
    return bool(present) and not missing


def list_hooks(
    *,
    settings_path=_DEFAULT_SETTINGS_PATH,
    hooks_home=_DEFAULT_HOOKS_HOME,
    out=print,
) -> int:
    """List builtin hooks with install status. One greppable line per builtin::

        name  [installed|partial|available]  trust=builtin  — description

    ``partial`` (#825): at least one binding present but not the full set.
    codegraph-on-grep has a single PostToolUse/Bash binding, so that shape
    is installed, not partial.
    When installed and the script carries a ``swarph-cli-bundle-version`` stamp
    (#830), a second line reports match / mismatch vs the running package.
    """
    settings = _load_settings(settings_path)
    hooks_home_p = Path(hooks_home).expanduser()
    for name in sorted(BUILTIN_HOOKS):
        bundle = BUILTIN_HOOKS[name]
        variants = _installed_command_variants(bundle, hooks_home)
        # Pick the first variant that has ANY binding coverage for reporting.
        present: list[str] = []
        missing: list[str] = [b.event for b in bundle.bindings]
        for c in variants:
            p, m = binding_coverage(settings, c, bundle)
            if len(p) > len(present):
                present, missing = p, m
        if present and not missing:
            status = "installed"
        elif present and missing:
            status = "partial"
        else:
            status = "available"
        out(f"{name}  [{status}]  trust=builtin  — {bundle.description}")
        if status == "partial":
            out(f"  bindings present: {', '.join(present) or '(none)'}")
            out(f"  bindings MISSING: {', '.join(missing)}  "
                f"— re-run: swarph hooks add {name}  (#825 fleet bind)")
            continue
        if status != "installed":
            continue
        script = (hooks_home_p / bundle.script_name).expanduser()
        stamped = _read_script_bundle_version(script)
        if stamped is None:
            if _BUNDLE_VERSION_PLACEHOLDER in bundle.script_body:
                out(f"  version: (no stamp in installed script)  "
                    f"running={_SWARPH_CLI_VERSION}  "
                    f"— re-run: swarph hooks add {name}  (#830)")
        elif stamped == _SWARPH_CLI_VERSION:
            out(f"  version: stamped={stamped}  running={_SWARPH_CLI_VERSION}  OK")
        else:
            out(f"  version: stamped={stamped}  running={_SWARPH_CLI_VERSION}  "
                f"MISMATCH — re-run: swarph hooks add {name}  (#830)")
    return 0


# --------------------------------------------------------------------------- #
# verify (#462): prove an installed hook still FIRES — or at least still CAN
# --------------------------------------------------------------------------- #

# A hook command containing any of these discards its own error stream: a dead
# hook and a quiet one produce THE SAME OBSERVABLE (nothing). Measured on
# lab-ovh 2026-08-18: 2 of 7 live hooks swallowed stderr unconditionally.
_SWALLOW_TOKENS = ("2>/dev/null", "2>NUL", "2>nul")

# Tokens that make a command a shell COMPOUND — more than one resolvable unit.
_COMPOUND_TOKENS = ("&&", "||", ";", "|", "$(", "`")

_SCRIPT_EXTS = (".py", ".sh", ".ps1", ".cmd", ".bat", ".vbs", ".js")


@dataclass(frozen=True)
class HookVerdict:
    """One configured hook's verify outcome. ``status`` is one of:
    OK | OK-COMPOUND | SWALLOWS-STDERR | MISSING | UNRESOLVABLE."""

    event: str
    matcher: str
    command: str
    status: str
    detail: str


def _tokenize(command: str) -> list[str]:
    """Split a hook command into tokens, honouring quotes, without a shell."""
    import shlex
    try:
        toks = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        toks = command.split()
    return [t.strip("'\"") for t in toks]


def _stderr_discard_reason(command: str, toks: list[str]) -> str | None:
    if any(tok in command for tok in _SWALLOW_TOKENS):
        return "direct stderr redirection to null"

    fd_target = {1: "stdout", 2: "stderr"}
    null_sink = {"/dev/null", "nul"}
    for tok in toks:
        m_file = re.match(r"^(?:(\d+)?)>([^&].*)$", tok)
        if m_file:
            fd = int(m_file.group(1) or "1")
            target = m_file.group(2).strip().strip("'\"").lower()
            fd_target[fd] = "null" if target in null_sink else f"file:{target}"
            continue
        m_dup = re.match(r"^(?:(\d+)?)>&(\d+)$", tok)
        if m_dup:
            lhs = int(m_dup.group(1) or "1")
            rhs = int(m_dup.group(2))
            fd_target[lhs] = fd_target.get(rhs, f"fd:{rhs}")

    if fd_target.get(2) == "null":
        return "stderr redirected to null via ordered redirections"
    return None


def _verify_one(event: str, matcher: str, command: str) -> HookVerdict:
    """Resolve a single hook command: can its parts be found AT ALL?

    Existence is not firing (#462's own title) — but a hook whose interpreter
    or script is GONE cannot fire, and that is the half a static check CAN
    prove. The swallow audit is the other half: a hook that discards stderr
    is armed-and-deaf BY DESIGN, so it is reported even when everything
    resolves.
    """
    problems: list[str] = []
    notes: list[str] = []
    diagnostics: list[str] = []

    toks = _tokenize(command)
    swallow_reason = _stderr_discard_reason(command, toks)
    if swallow_reason:
        notes.append(f"discards errors ({swallow_reason}) — a dead hook and a "
                     f"quiet one read identically (#462)")
    if re.search(r"\|\|\s*true\b", command):
        diagnostics.append("suppresses non-zero exit status via '|| true'")
    compound = any(t in command for t in _COMPOUND_TOKENS)
    if not toks:
        return HookVerdict(event, matcher, command, "UNRESOLVABLE",
                           "empty command")

    head = toks[0]
    looks_like_path = ("/" in head or "\\" in head or head.startswith("~")
                       or head.endswith(_SCRIPT_EXTS))
    if looks_like_path:
        p = Path(head).expanduser()
        if not p.exists():
            problems.append(f"script {head!r} does not exist")
        elif os.name != "nt" and not os.access(p, os.X_OK) and \
                head.endswith(_SCRIPT_EXTS):
            problems.append(f"script {head!r} is not executable")
    elif "=" in head:
        # A shell ASSIGNMENT prefix (`s=$(...)`, `FOO=1 cmd ...`) — the verb
        # position is later in the compound, and the script-argument walk
        # below is what can still be proven.
        pass
    else:
        # A bare verb: an interpreter, a CLI on PATH, or a shell builtin.
        if shutil.which(head) is None and head not in ("echo", "cd", "set"):
            problems.append(f"verb {head!r} not found on PATH")

    # Any token that names a script path must exist (interpreter prefixes are
    # the common shape: `python3 ~/.swarph/hooks/x.py`).
    for tok in toks[1:]:
        if tok.endswith(_SCRIPT_EXTS) and ("/" in tok or "\\" in tok
                                           or tok.startswith("~")):
            if not Path(tok).expanduser().exists():
                problems.append(f"script argument {tok!r} does not exist")

    if problems:
        return HookVerdict(event, matcher, command, "MISSING",
                           "; ".join(problems))
    if notes:
        return HookVerdict(event, matcher, command, "SWALLOWS-STDERR",
                           "; ".join(notes))
    if compound:
        detail = ("compound shell command — parts resolve; firing "
                  "itself is not statically provable")
        if diagnostics:
            detail = f"{detail}; {'; '.join(diagnostics)}"
        return HookVerdict(event, matcher, command, "OK-COMPOUND",
                           detail)
    return HookVerdict(event, matcher, command, "OK", "command resolves")


def verify_hooks(
    *,
    settings_path=_DEFAULT_SETTINGS_PATH,
    out=print,
) -> int:
    """``swarph hooks verify`` — per-hook existence + swallow report.

    #462: nothing verified that an installed hook still FIRES; a dead hook and
    a quiet one were indistinguishable. This verb proves the static half
    (interpreter/script/verb EXISTS) and names the dynamic half unprovable
    (firing needs a marker convention — the liveness half of the card).

    ABSENCE IS AN EXPLICIT LINE, never an empty result: a settings file with
    no hooks says so, in words.

    Exit 1 if any hook is MISSING/UNRESOLVABLE. SWALLOWS-STDERR is a printed
    warning, not a failure — the hook CAN fire, it just could never tell you
    it stopped.
    """
    path = Path(settings_path).expanduser()
    if not path.exists():
        out(f"swarph hooks verify: {path} does not exist — ZERO hooks "
            f"configured. If you expected hooks here, that absence IS the "
            f"finding.")
        return 1
    settings = _load_settings(str(path))
    hooks_block = (settings or {}).get("hooks") or {}
    verdicts: list[HookVerdict] = []
    for event in sorted(hooks_block):
        for entry in hooks_block[event] or []:
            matcher = entry.get("matcher", "")
            for h in entry.get("hooks", []) or []:
                if h.get("type", "command") != "command":
                    verdicts.append(HookVerdict(event, matcher, str(h),
                                                "UNRESOLVABLE",
                                                f"non-command hook type "
                                                f"{h.get('type')!r}"))
                    continue
                verdicts.append(_verify_one(event, matcher,
                                            h.get("command", "")))

    if not verdicts:
        out(f"swarph hooks verify: {path} configures ZERO hooks — an empty "
            f"hook block and a missing one must never read the same.")
        return 1

    worst = 0
    for v in verdicts:
        label = f"{v.event}" + (f"[{v.matcher}]" if v.matcher else "")
        out(f"{v.status:<16} {label:<28} {v.command}")
        if v.status not in ("OK", "OK-COMPOUND"):
            out(f"{'':<16} {'':<28} -> {v.detail}")
        if v.status in ("MISSING", "UNRESOLVABLE"):
            worst = 1
    n_bad = sum(1 for v in verdicts if v.status in ("MISSING", "UNRESOLVABLE"))
    n_swallow = sum(1 for v in verdicts if v.status == "SWALLOWS-STDERR")
    out(f"-- {len(verdicts)} hook(s): {n_bad} broken, {n_swallow} deaf-by-design "
        f"(existence proven; FIRING needs the liveness-marker half of #462)")
    return worst


# --------------------------------------------------------------------------- #
# CLI surface (T3): swarph hooks add <name|path> [--yes]
# --------------------------------------------------------------------------- #


# The commons sigil. A ``target`` starting with this is a PUBLISHED reference
# (commons / another cell). v1 supports builtin + local ONLY — a published
# reference FAILS CLOSED (never installs an unreviewed peer's code).
_PUBLISHED_SIGIL = "@"


def _resolve_add_target(target: str) -> HookBundle:
    """Resolve an ``add`` target to a bundle, failing closed on published refs.

    A ``target`` starting with ``@`` is a published/commons reference. v1's
    trust gate REFUSES it outright (the real security evaluation is v2, scope
    §3.1) — raising ``ValueError`` BEFORE any builtin/local resolution so the
    add path mutates nothing. Otherwise: builtin name first, else local dir.
    """
    if target.startswith(_PUBLISHED_SIGIL):
        available = ", ".join(sorted(BUILTIN_HOOKS))
        raise ValueError(
            f"published hook {target!r} is not yet trusted — install a builtin "
            f"(available: {available}) or a local bundle dir you've reviewed; "
            f"signed-publisher + security-gate support is coming (scope §3.1)"
        )
    return _resolve_bundle(target)


def _resolve_bundle(target: str) -> HookBundle:
    """Resolve ``target`` to a bundle: builtin name first, else local dir.

    Raises ``ValueError`` (with the builtin list) when ``target`` is neither a
    known builtin nor an existing local bundle directory.
    """
    if target in BUILTIN_HOOKS:
        return resolve_builtin(target)
    if Path(target).expanduser().is_dir():
        return resolve_local(target)
    available = ", ".join(sorted(BUILTIN_HOOKS))
    raise ValueError(
        f"unknown hook {target!r} — not a builtin (available: {available}) "
        f"and not a local bundle dir"
    )


def run_hooks(
    argv: list[str] | None = None,
    *,
    settings_path=_DEFAULT_SETTINGS_PATH,
    hooks_home=_DEFAULT_HOOKS_HOME,
) -> int:
    """``swarph hooks`` dispatch: ``init`` / ``add`` / ``list`` / ``remove``.

    ``settings_path``/``hooks_home`` default to the real ``~`` locations but are
    overridable — the test seam for pointing the whole command at tmp paths
    without monkeypatching the default-path constants.
    """
    if argv is None:
        argv = sys.argv[2:]  # skip "swarph hooks"

    parser = argparse.ArgumentParser(
        prog="swarph hooks",
        description="Manage Claude Code hooks (builtin or local bundle).",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    init = sub.add_parser(
        "init", help="install the recommended bundled set (cell-resilience)"
    )
    init.add_argument(
        "--yes",
        action="store_true",
        help="skip confirmation prompts (no-op for trusted builtins, "
        "future-proofs against recommended local bundles)",
    )

    add = sub.add_parser("add", help="install a builtin or local hook bundle")
    add.add_argument(
        "target",
        help="builtin hook name (e.g. cell-resilience) or a local bundle dir "
        "containing hook.json + its script",
    )
    add.add_argument(
        "--yes",
        action="store_true",
        help="skip the confirmation prompt for local (untrusted) bundles",
    )

    sub.add_parser("list", help="list builtin hooks and their install status")
    sub.add_parser(
        "status",
        help="alias of list — also reports bundle-version stamp vs running "
        "swarph-cli (#830)",
    )

    sub.add_parser(
        "verify",
        help="prove every CONFIGURED hook can still fire: interpreter/script "
        "resolves, per-hook report, swallow audit (#462)",
    )

    sub.add_parser(
        "touch-activity",
        help="touch this cell's watchdog liveness marker (used by the "
        "activity-marker bundle on PreToolUse/Stop; #2). Best-effort, always 0.",
    )

    remove = sub.add_parser("remove", help="uninstall a builtin hook by name")
    remove.add_argument(
        "name",
        help="builtin hook name to uninstall (e.g. cell-resilience)",
    )

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    if args.action == "touch-activity":
        return touch_activity([])

    if args.action == "init":
        try:
            return init_hooks(
                settings_path=settings_path,
                hooks_home=hooks_home,
                assume_yes=args.yes,
            )
        except (ValueError, OSError) as exc:
            print(f"swarph hooks: {exc}", file=sys.stderr)
            return 2

    if args.action == "add":
        try:
            bundle = _resolve_add_target(args.target)
        except (ValueError, FileNotFoundError) as exc:
            print(f"swarph hooks: {exc}", file=sys.stderr)
            return 2
        try:
            return install_hook(
                bundle,
                settings_path=settings_path,
                hooks_home=hooks_home,
                assume_yes=args.yes,
            )
        except (ValueError, OSError) as exc:
            print(f"swarph hooks: {exc}", file=sys.stderr)
            return 2

    if args.action in ("list", "status"):
        return list_hooks(settings_path=settings_path, hooks_home=hooks_home)

    if args.action == "verify":
        return verify_hooks(settings_path=settings_path)

    if args.action == "remove":
        try:
            bundle = resolve_builtin(args.name)
        except ValueError as exc:
            print(
                f"swarph hooks: {exc}; remove targets builtins by name "
                f"(local-remove-by-path is a future nicety)",
                file=sys.stderr,
            )
            return 2
        return uninstall_hook(
            bundle, settings_path=settings_path, hooks_home=hooks_home
        )

    parser.error(f"unknown action: {args.action}")
    return 2
