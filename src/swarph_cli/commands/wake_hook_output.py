"""``swarph wake-hook-output`` — board card #482 silent-wake SessionStart callback.

Called BY the session-start hook installed via ``swarph install-wake-hook``.
The harness is baked into the installed command (``--harness``), so this
callback never has to guess which output shape the caller expects.

Per-provider product (the card's accepted two-valued design — the real
distinction is not WHICH harness, it is WHERE THE WAKE LIVES):

* ``claude`` / ``codex`` → ARM-INSTRUCTION. The wake lives in the harness:
  emit the watch pipeline (tail -F inbox.log | dm_notify_filter) as
  additionalContext so the agent arms it as a background watch.
* ``grok`` → the same arm instruction, with the pipeline wrapped in
  ``timeout -k 5s 590m`` and one ``[MESH WAKE EXPIRED]`` line. Grok caps a
  background task at 10h (measured 2026-10-01); the wrapper exits 10
  minutes early so the stop is a wake, not a SIGKILL the session never
  sees. The duration is one unit: coreutils timeout rejects ``9h50m``.
* ``cursor`` → ARM-INSTRUCTION, same pipeline as claude/codex, emitted in
  Cursor's ``additional_context`` envelope (the ``~/.cursor/hooks.json``
  sessionStart shape). The wake is the session-armed tail. A missing or
  stale ``mesh-sidecar/inbox.log`` is said loudly in that same context;
  the hook does not report a tmux push sink as the wake.
* anything else → LOUD REFUSAL: say in the session context that this
  harness has no supported wake path, so a silent gap cannot masquerade
  as armed.

Failure-mode invariant (same as ``swarph hook-output``): exit 0 on every
error path. The hook MUST NOT block session startup — worst case is a
loud context line, never a refused session.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from swarph_cli import identity
from swarph_cli.cell import (
    CellError,
    cells_dir,
    discover_cell_in_cwd,
    load_cell,
)
import swarph_cli.proc_limit as proc_limit

_ARM_HARNESSES = ("claude", "codex", "muse", "opencode", "grok")
_INJECT_HARNESSES = ("antigravity",)
_VERIFY_HARNESSES = ("cursor",)
_KNOWN_HARNESSES = _ARM_HARNESSES + _INJECT_HARNESSES + _VERIFY_HARNESSES


_FILTER_MODULE = "swarph_cli.scripts.dm_notify_filter"
# Same default as `swarph monitor arm-check --max-age-s` (15 minutes).
_INBOX_MAX_AGE_S = 15 * 60
_EXPIRED_LINE = "[MESH WAKE EXPIRED] re-arm the inbox tail now"
# Harnesses whose background tasks die at a cap. The wrapper is that cap
# minus 10 minutes, as one unit coreutils timeout accepts. Grok's cap is
# 10h (grok-researcher, 2026-10-01); "9h50m" is rejected as an invalid
# time interval on this box.
_HARNESS_TIMEOUT = {"grok": "590m"}


def _read_stdin_payload() -> dict[str, Any]:
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
            # PS 5.1 native pipes prefix a (double) UTF-8 BOM; strip before
            # parse or the hook is an invisible no-op on that membrane.
            if raw.strip():
                return json.loads(raw.lstrip("\ufeff"))
    except Exception:
        pass
    return {}


def _emit(payload: dict[str, Any], *, harness: str) -> int:
    """Emit context in the shape the calling harness expects.

    The unknown-harness refusal emits BOTH known envelope shapes in one
    JSON object — a harness reads the key it knows and ignores the other.
    This is still a guess: a harness with a third shape renders nothing,
    and the refusal is silent there. That limit is not testable from here
    (PR #254 review, finding 1), so it is stated rather than asserted away.
    """
    context = payload.get("context", "")
    if harness in _VERIFY_HARNESSES:
        # Cursor sessionStart: {"env": {...}, "additional_context": "..."}
        print(json.dumps({"additional_context": context}))
    elif harness in _INJECT_HARNESSES:
        # Antigravity PreInvocation shape: {"injectSteps": [{"ephemeralMessage": "..."}]}
        if not context:
            print(json.dumps({"injectSteps": []}))
        else:
            print(
                json.dumps(
                    {
                        "injectSteps": [
                            {
                                "ephemeralMessage": context,
                            }
                        ]
                    }
                )
            )

    elif harness in _ARM_HARNESSES:
        # Claude Code / Codex SessionStart shape.
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": context,
                    }
                }
            )
        )
    else:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": context,
                    },
                    "additional_context": context,
                }
            )
        )

    return 0


def _tmux_session_cell() -> Optional[tuple[str, str]]:
    """Session-local identity: the tmux session name, validated against
    cells_dir. Returns (name, source) or None.

    The precedent is the Stop hook in the same settings file, which resolves
    identity from `tmux display-message -p '#S'`. Copy its RESOLUTION, never
    its FALLBACK (card #527): a session outside tmux must fall THROUGH to the
    next source, never default to the box owner. An unknown session name
    falls through too — a tmux session called "scratch" must not invent a
    cell called "scratch".
    """
    if not os.environ.get("TMUX"):
        return None
    try:
        proc = proc_limit.call(subprocess.run, 
            ["tmux", "display-message", "-p", "#S"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5,
         role="loop", site="wake_hook_output.154")
    except Exception:
        return None
    session = proc.stdout.strip()
    if proc.returncode != 0 or not session:
        return None
    candidate = cells_dir() / f"{session}.yaml"
    if not candidate.is_file():
        return None
    try:
        cell = load_cell(candidate)
    except CellError:
        return None
    name = getattr(cell, "name", None) or getattr(cell, "role", None) or session
    return str(name), f"tmux session '{session}'"


def _resolve_cell(explicit: Optional[str] = None) -> tuple[Optional[str], str]:
    """Cell-name resolution, MOST-LOCAL first. Returns (name, source).

    1. tmux session name (session-local, validated against cells_dir) —
       outranks ``--cell`` BECAUSE the defect in card #527 is a box-global
       baked name lying to every session on a multi-cell box; the
       session-local signal must outrank it or the fix is void
    2. ``--cell`` baked into the installed hook command (explicit, but only
       as local as the scope it was installed at)
    3. ``$SWARPH_SELF`` — the mesh's existing self-name convention
       (``swarph monitor --as`` honors it too). On a shared box this is
       THE BOX OWNER'S identity (mesh's own --as help says so; the box-wide
       settings env may pin it, card #360), so the source is reported
       alongside the name: a verified verdict about the wrong cell is worse
       than no verdict.
    4. cwd discovery: ./cell.yaml, then cells_dir/<basename(cwd)>.yaml —
       weakest, since harness sessions do not necessarily start in a
       cell-named directory
    5. unresolved — the caller must REFUSE LOUDLY, never guess
    """
    tmux = _tmux_session_cell()
    if tmux is not None:
        name, source = tmux
        # An overridden --cell must be NAMED, never silently ignored
        # (lab-ovh on #527: same defect shape as an ignored filter
        # returning an unfiltered superset that looks filtered). The
        # precedence stands — the override is reported, not swallowed.
        if explicit and explicit != name:
            source = f"{source} (overrode install-time --cell '{explicit}')"
        return name, source
    if explicit:
        return explicit, "install-time --cell"
    env_self = identity.declared(env=identity.SELF_ONLY)[0] or ""
    if env_self:
        return env_self, "$SWARPH_SELF"
    cwd_local = discover_cell_in_cwd()
    candidates = [cwd_local] if cwd_local is not None else []
    cwd_basename = Path.cwd().name
    if cwd_basename:
        fallback = cells_dir() / f"{cwd_basename}.yaml"
        if fallback.is_file():
            candidates.append(fallback)
    for path in candidates:
        try:
            cell = load_cell(path)
        except CellError:
            continue
        name = getattr(cell, "name", None) or getattr(cell, "role", None)
        if name:
            return str(name), f"cwd discovery ({path})"
    return None, "unresolved"


def _sidecar_dir(cell_name: str) -> Path:
    # Mirrors mesh._default_sidecar_state_dir without importing the mesh
    # command module into the hook's startup path.
    return Path.home() / "swarph_state" / cell_name / "mesh-sidecar"


def _provenance_note(source: str) -> str:
    """Name the resolution source so a wrong-cell outcome is VISIBLE. The
    $SWARPH_SELF case gets the full warning: on a shared box it is the box
    owner's identity (card #360), and a confident line about the wrong cell
    is worse than no line."""
    if source == "$SWARPH_SELF":
        return (
            " (identity from $SWARPH_SELF — on a shared box that is the box "
            "owner's cell; if this session is not that cell, this line is "
            "about the wrong wake)"
        )
    return f" (identity from {source})"


def _watch_pipeline(inbox: Path, interpreter: str) -> str:
    return f'tail -n 0 -F "{inbox}" | "{interpreter}" -u -m {_FILTER_MODULE}'


def _loud_stop(pipeline: str, duration: str) -> str:
    """Self-expire before the harness kills the task, then say so.

    ``-k 5s`` sends KILL if the tail is still up after TERM. A single-quoted
    ``sh -c`` matches the pipeline, which quotes paths with double quotes.
    """
    return (
        f"timeout -k 5s {duration} sh -c '{pipeline}'; "
        f"echo '{_EXPIRED_LINE}'"
    )


def _arm_instruction(
    cell_name: Optional[str],
    source: str = "unresolved",
    harness: str = "",
) -> str:
    interpreter = sys.executable
    if not cell_name:
        # CANNOT-RESOLVE is a LOUD REFUSAL, never a placeholder (card #527
        # task 1): an instruction that says "substitute <cell> yourself"
        # invites the session to guess — and on a shared box the guess is
        # the box-wide $SWARPH_SELF, i.e. the box owner, i.e. the F3
        # wrong-cell hazard armed by the session's own hand.
        return (
            "[swarph silent-wake] CANNOT RESOLVE which cell this session is: "
            "no tmux session name matching a cell, no install-time --cell, "
            "no $SWARPH_SELF, no cell.yaml discoverable from this cwd. "
            "DO NOT arm a DM watch for a guessed cell — a watch on the wrong "
            "inbox is worse than none: it looks armed while your own DMs "
            "arrive unnoticed. Once you know which cell this session is, arm "
            "it yourself: `tail -n 0 -F \"$HOME/swarph_state/<cell>/mesh-sidecar/"
            f"inbox.log\" | \"{interpreter}\" -u -m {_FILTER_MODULE}` and verify "
            "with `swarph monitor status --as <cell>`."
        )
    inbox = _sidecar_dir(cell_name) / "inbox.log"
    # #729: refuse stale/missing BEFORE claiming armed. Same mesh-sidecar
    # inbox.log the modern monitor writes — never inbox_watcher.log.
    arm_check = (
        f'"{interpreter}" -m swarph_cli monitor arm-check '
        f'--as {cell_name} --path "{inbox}"'
    )
    pipeline = _watch_pipeline(inbox, interpreter)
    cap = _HARNESS_TIMEOUT.get(harness)
    if cap:
        pipeline = _loud_stop(pipeline, cap)
    return (
        "[swarph silent-wake] This cell's DM wake lives in THIS harness. "
        "BEFORE arming, refuse a missing/stale inbox.log (#729):\n"
        f"  {arm_check}\n"
        "Exit 0 only — then arm as a persistent background watch:\n"
        f"  {pipeline}\n"
        "The filter prints one [MESH DM] line per real DM (receipts and "
        "monitor chatter are dropped), alerts once per quiet period after "
        "--idle-seconds of silence, and exits loudly on inbox EOF. "
        "Run it unbuffered (-u is in the command) — a buffered watch is "
        "silent while looking armed, which is the failure this exists to "
        "prevent. Verify the swarph monitor is running with "
        "`swarph monitor status`.\n"
        "ARM EXACTLY ONE WAKE SOURCE: if a swarph monitor push sink "
        "(tmux:<cell>) or another watch already wakes this cell, do NOT "
        "arm a second one. Overlapping wakes can abort an in-flight turn, "
        "and the abort is invisible in every success counter."
        + _provenance_note(source)
    )


def _inbox_verdict(cell_name: str) -> str:
    """Loud line when this cell's sidecar inbox.log is missing or stale.

    The arm instruction tells the session to run ``monitor arm-check``
    before tailing. Cursor's session context also states the verdict
    itself, so a missing or stale log is visible without a second command.
    A fresh log returns "" — nothing extra to say.
    """
    path = _sidecar_dir(cell_name) / "inbox.log"
    if not path.exists():
        return (
            f"[swarph silent-wake] INBOX MISSING for {cell_name}: {path} "
            "is not there. Do NOT claim the wake is armed. The tail below "
            "waits on a file nothing is writing until the sidecar creates it."
        )
    try:
        age = time.time() - path.stat().st_mtime
    except OSError as exc:
        return (
            f"[swarph silent-wake] INBOX UNREADABLE for {cell_name}: "
            f"cannot stat {path}: {exc}. Do NOT claim the wake is armed."
        )
    if age > _INBOX_MAX_AGE_S:
        return (
            f"[swarph silent-wake] INBOX STALE for {cell_name}: {path} "
            f"age={int(age)}s > max-age-s={_INBOX_MAX_AGE_S}. "
            "Do NOT claim the wake is armed. A tail on a log that is not "
            "moving looks armed and hears nothing."
        )
    return ""


def _cursor_context(cell_name: Optional[str], source: str) -> str:
    """Claude/codex pipeline, Cursor envelope, plus the inbox verdict."""
    instruction = _arm_instruction(cell_name, source)
    if not cell_name:
        return instruction
    verdict = _inbox_verdict(cell_name)
    if not verdict:
        return instruction
    return verdict + "\n" + instruction


def _verify_report(cell_name: Optional[str], source: str = "unresolved") -> str:
    if not cell_name:
        return (
            "[swarph silent-wake] CANNOT VERIFY the DM wake: every "
            "resolution source failed — no tmux session name matching a "
            "cell, no install-time --cell, no $SWARPH_SELF, no cell.yaml "
            "discoverable from this cwd — so I do not know which cell this "
            "session is. If this session is a mesh cell, DMs may arrive "
            "unnoticed. Run `swarph monitor status --as <cell>` yourself."
        )
    # Finding 3 (PR #254 review): a name resolved from the ambient
    # environment can be the BOX OWNER'S identity on a shared box. Name
    # the source in the verdict so a wrong-cell verification is visible
    # in the message rather than hidden behind a confident ARMED.
    provenance = (
        f" (identity from {source} — on a shared box that is the box "
        "owner's cell; if this session is not that cell, this verdict "
        "is about the wrong wake)"
        if source == "$SWARPH_SELF"
        else f" (identity from {source})"
    )
    try:
        proc = proc_limit.call(subprocess.run, 
            [
                sys.executable,
                "-m",
                "swarph_cli",
                "monitor",
                "status",
                "--as",
                cell_name,
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
         role="loop", site="wake_hook_output.384")
    except Exception as exc:
        return (
            f"[swarph silent-wake] CANNOT VERIFY the DM wake for "
            f"{cell_name}: `swarph monitor status` failed to run ({exc}). "
            "Treat the wake as UNARMED until proven otherwise."
        )
    # Exit-code semantics of `monitor status`: 2 = error/refusal, 1 = DMs
    # pending (NOT a failure), 0 = clean. So parse the JSON first and only
    # treat rc==2 or unparseable output as "cannot verify".
    try:
        status = json.loads(proc.stdout)
    except json.JSONDecodeError:
        detail = proc.stderr.strip() or proc.stdout.strip() or "no detail"
        return (
            f"[swarph silent-wake] CANNOT VERIFY the DM wake for "
            f"{cell_name}: `swarph monitor status` failed ({detail}). "
            "Treat the wake as UNARMED until proven otherwise."
        )
    # Finding 2 (PR #254 review): an absent field is schema drift, not a
    # negative — route it to CANNOT VERIFY rather than reporting a
    # specific wrong diagnosis with a specific wrong remedy.
    if proc.returncode == 2:
        return (
            f"[swarph silent-wake] WAKE NOT ARMED for {cell_name}: the "
            "swarph monitor is not running. Start it (`swarph monitor "
            f"start --as {cell_name} --sink tmux:{cell_name}`) or DMs "
            "arrive unnoticed." + provenance
        )
    if "running" not in status:
        return (
            f"[swarph silent-wake] CANNOT VERIFY the DM wake for "
            f"{cell_name}: `monitor status` output has no 'running' field "
            "(schema drift?). Treat the wake as UNARMED until proven "
            "otherwise." + provenance
        )
    if not status["running"]:
        return (
            f"[swarph silent-wake] WAKE NOT ARMED for {cell_name}: the "
            "swarph monitor is not running. Start it (`swarph monitor "
            f"start --as {cell_name} --sink tmux:{cell_name}`) or DMs "
            "arrive unnoticed." + provenance
        )
    if "sinks" not in status:
        return (
            f"[swarph silent-wake] CANNOT VERIFY the DM wake for "
            f"{cell_name}: `monitor status` output has no 'sinks' field "
            "(schema drift?). Treat the wake as UNARMED until proven "
            "otherwise." + provenance
        )
    sinks = [s for s in status["sinks"] if isinstance(s, dict)]
    push_sinks = [
        s["name"] for s in sinks if s.get("is_push") is True and s.get("name")
    ]
    if push_sinks:
        return (
            f"[swarph silent-wake] DM wake ARMED for {cell_name}: swarph "
            f"monitor push sink(s) {', '.join(push_sinks)} deliver DMs into "
            "this session. Mid-session silence detection is the monitor's "
            "job, not this hook's — this verification covers "
            "session start only." + provenance
        )
    if any("is_push" not in s for s in sinks):
        return (
            f"[swarph silent-wake] CANNOT VERIFY the DM wake for "
            f"{cell_name}: sink entries lack the 'is_push' field (schema "
            "drift?), so push coverage cannot be determined. Treat the "
            "wake as UNARMED until proven otherwise." + provenance
        )
    configured = status.get("configured_sinks") or []
    return (
        f"[swarph silent-wake] WAKE NOT ARMED for {cell_name}: the monitor "
        "is running but has NO push sink "
        f"(configured: {', '.join(str(c) for c in configured) or 'none'}). "
        "DMs will land in the inbox with nothing to wake this session. "
        f"Add one, e.g. `swarph monitor start --as {cell_name} --sink "
        f"tmux:{cell_name}`." + provenance
    )


_PROC_ROOT = Path("/proc")
_OPTOUT_TRUTHY = ("1", "true", "yes", "on")
_STOP_INBOX_FRESH_S = 300.0


def _emit_stop(payload: dict[str, Any]) -> int:
    print(json.dumps(payload))
    return 0


def _swarph_subcommand(argv: list[str]) -> list[str]:
    """Return the subcommand arguments following an anchored swarph entry point."""
    if not argv:
        return []
    exe = os.path.basename(argv[0])
    if exe == "swarph":
        return argv[1:]
    if not exe.startswith("python"):
        return []
    if argv[1:3] == ["-m", "swarph_cli"]:
        return argv[3:]
    if len(argv) > 1 and os.path.basename(argv[1]) == "swarph":
        return argv[2:]
    return []


def _cmdline_matches_wait(argv: list[str], cell: str) -> bool:
    """Return True iff argv invokes ``swarph mesh wait --once`` targeting ``cell``."""
    if not cell:
        return False
    sub = _swarph_subcommand(argv)
    if sub[:2] != ["mesh", "wait"]:
        return False
    rest = sub[2:]
    if "--once" not in rest:
        return False
    if f"--as={cell}" in rest:
        return True
    return any(
        rest[i] == "--as" and rest[i + 1] == cell
        for i in range(len(rest) - 1)
    )


def _wait_process_running(cell: str) -> bool:
    """Check whether a live ``swarph mesh wait`` process is running for ``cell``."""
    self_pid = os.getpid()
    if _PROC_ROOT.is_dir():
        try:
            entries = list(_PROC_ROOT.iterdir())
        except OSError:
            return False
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                if int(entry.name) == self_pid:
                    continue
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if not raw:
                continue
            argv = [
                part.decode("utf-8", errors="replace")
                for part in raw.split(b"\x00")
                if part
            ]
            if _cmdline_matches_wait(argv, cell):
                return True
        return False

    try:
        proc = proc_limit.call(subprocess.run, 
            ["ps", "-eo", "pid=,args="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
         role="loop", site="wake_hook_output.553")
    except Exception:
        return False
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) < 2:
            continue
        pid_str, cmdline = parts
        if pid_str.isdigit() and int(pid_str) == self_pid:
            continue
        try:
            argv = shlex.split(cmdline)
        except ValueError:
            continue
        if _cmdline_matches_wait(argv, cell):
            return True
    return False


def _sidecar_ready(cell_name: str) -> bool:
    """Return True if the cell's sidecar inbox is fresh or its monitor is live."""
    from swarph_cli.channel import sidecar_of

    side = sidecar_of(cell_name)
    inbox = side / "inbox.log"
    if not inbox.is_file():
        return False
    try:
        age = time.time() - inbox.stat().st_mtime
    except OSError:
        return False
    if age <= _STOP_INBOX_FRESH_S:
        return True
    try:
        from swarph_cli.commands.mesh import pidfile_status

        status, _ = pidfile_status(side / "monitor.pid")
        return status == "live_ours"
    except Exception:
        return False


def _handle_antigravity_stop(cell: Optional[str], max_wait_s: int) -> int:
    """Fail-open Antigravity Stop hook keeping ``swarph mesh wait --once`` armed."""
    try:
        if (
            os.environ.get("SWARPH_DISABLE_WAIT_STOP_HOOK", "").strip().lower()
            in _OPTOUT_TRUTHY
        ):
            return _emit_stop({})
        if (Path.home() / ".swarph" / "disable-wait-stop-hook").exists():
            return _emit_stop({})

        payload = _read_stdin_payload()
        if not isinstance(payload, dict) or not payload:
            return _emit_stop({})

        _STOP_CLEAN_REASONS = ("model_stop", "NO_TOOL_CALL")
        if payload.get("error"):
            return _emit_stop({})

        term_reason = payload.get("terminationReason")
        if term_reason is not None and term_reason not in _STOP_CLEAN_REASONS:
            return _emit_stop({})

        if payload.get("fullyIdle") is not True:
            return _emit_stop({})

        exec_num = payload.get("executionNum")
        if (
            isinstance(exec_num, int)
            and not isinstance(exec_num, bool)
            and exec_num > 2
        ):
            return _emit_stop({})

        cell_name, _ = _resolve_cell(cell)
        if cell_name is None:
            return _emit_stop({})

        if _wait_process_running(cell_name):
            return _emit_stop({})

        if not _sidecar_ready(cell_name):
            return _emit_stop({})

        return _emit_stop(
            {
                "decision": "continue",
                "reason": (
                    f"No `swarph mesh wait` background watcher is armed for {cell_name}. "
                    f"Start `swarph mesh wait --once --as {cell_name} --max-wait-s {max_wait_s}` "
                    "in the background before going idle."
                ),
            }
        )
    except Exception:
        return _emit_stop({})


def run_wake_hook_output(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="swarph wake-hook-output")
    p.add_argument(
        "--harness",
        required=True,
        help="harness that invoked this hook (baked in at install time)",
    )
    p.add_argument(
        "--cell",
        default=None,
        help="cell name baked in at install time (outranked by the tmux "
        "session name, wins over $SWARPH_SELF and cwd discovery)",
    )
    p.add_argument(
        "--event",
        choices=("session-start", "stop"),
        default="session-start",
        help="hook event to render for (default: session-start)",
    )
    p.add_argument(
        "--max-wait-s",
        type=int,
        default=1500,
        help="max wait seconds suggested to swarph mesh wait --once (default: 1500)",
    )
    args = p.parse_args(argv)

    harness = args.harness.strip().lower()
    if args.event == "stop":
        if harness != "antigravity":
            return _emit_stop({})
        max_wait_s = args.max_wait_s if args.max_wait_s > 0 else 1500
        return _handle_antigravity_stop(args.cell, max_wait_s)

    stdin_data = _read_stdin_payload()
    from swarph_cli.shim_ledger import record_shim_firing
    if harness not in _KNOWN_HARNESSES:
        record_shim_firing(
            "claude-settings-sessionstart-wake-hook",
            cell=args.cell,
            outcome="error",
        )
        return _emit(
            {
                "context": (
                    f"[swarph silent-wake] UNSUPPORTED HARNESS {args.harness!r}: "
                    "swarph has no wake product for it. This session has NO "
                    "DM wake path — DMs will arrive unnoticed unless you arm "
                    "one manually. Known harnesses: "
                    + ", ".join(_KNOWN_HARNESSES)
                )
            },
            harness="unknown",  # dual-envelope refusal; see _emit
        )

    # Antigravity PreInvocation fires per invocation. Only inject on the first turn (invocationNum == 1)
    # to prevent turn-by-turn context spam.
    if harness == "antigravity":
        inv_num = stdin_data.get("invocationNum")
        if isinstance(inv_num, int) and inv_num > 1:
            record_shim_firing(
                "claude-settings-sessionstart-wake-hook",
                cell=args.cell,
                outcome="skipped",
            )
            return _emit({"context": ""}, harness=harness)

    cell_name, cell_source = _resolve_cell(args.cell)
    record_shim_firing(
        "claude-settings-sessionstart-wake-hook",
        cell=cell_name,
        outcome="fired",
    )

    if harness == "cursor":
        return _emit(
            {"context": _cursor_context(cell_name, cell_source)}, harness=harness
        )
    if harness in _ARM_HARNESSES:
        return _emit(
            {"context": _arm_instruction(cell_name, cell_source, harness)},
            harness=harness,
        )
    return _emit(
        {"context": _verify_report(cell_name, cell_source)}, harness=harness
    )


