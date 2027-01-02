"""``swarph monitor`` — observe mesh DMs, deliver them to named, pluggable sinks.

Card #122. The engine (state model, sinks, ledgers, pidfile) lives in
``commands/mesh.py`` next to the gateway primitives it drives; this module is the
CLI surface only, so there is exactly one implementation under both this verb and
its deprecated alias ``swarph mesh sidecar``.

    swarph monitor start  [--deliver SINK]... [--poll-s N] [--wake-min-interval-s N]
    swarph monitor status [--json] [--brief]
    swarph monitor stop

WHY THIS VERB EXISTS. ``mesh sidecar`` had exactly one delivery mechanism: poke a
tmux pane. With only one sink, nothing forced anyone to separate "I read this
message" from "somebody was told about it", so ``last_msg_id`` came to mean both
and a dead pane froze the cursor forever (PR #138 fixed the symptom; this fixes
the cause).

WHY ``pull`` IS THE DEFAULT. Every PUSH sink's liveness is a precondition for
hearing anything, and the mesh has gone silently deaf twice that way: a tmux crash
or resume kills the wake Monitor, SessionStart drains but does not re-arm, and the
cell reaches a state indistinguishable from "no mail has arrived". A pull check
run BY the cell (``swarph monitor status``) lives one layer above tmux and
therefore cannot die with it. The honest limit: pull only fires when the cell is
awake enough to run it, which is exactly what push is for — so they compose.
``tmux:`` is the optimization; status-pull is the guarantee.

Designed for a SessionStart hook:

    swarph monitor start && swarph monitor status --brief

``start`` is idempotent, fast and silent when already running; ``status --brief``
prints nothing at all when there is nothing to say.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from swarph_cli import identity
from swarph_cli.gateway_default import env_gateway

from . import mesh
import swarph_cli.proc_limit as proc_limit


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="swarph monitor",
        description="Observe mesh DMs and deliver them to pluggable sinks.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    from swarph_cli import cell_wake
    cell_wake.add_arguments(sub.add_parser(
        "wake-from-inbox", help="tokenless wake from a proxy monitor's inbox.log"))

    start = sub.add_parser("start", help="start the monitor (idempotent)")
    start.add_argument(
        "--deliver",
        action="append",
        default=[],
        metavar="SINK",
        help="repeatable; pull (default) | tmux:<target> | tmux-notify:<target> "
        "| stdout | none | cursor-print:<cell> | muse:<session> | codex:<thread>. "
        "Each sink gets its OWN delivery ledger.",
    )
    start.add_argument("--poll-s", type=int, default=mesh._DEFAULT_POLL_S)
    start.add_argument(
        "--wake-min-interval-s",
        type=int,
        default=mesh._DEFAULT_WAKE_MIN_INTERVAL_S,
        help="minimum seconds between pushes to any one sink",
    )
    start.add_argument(
        "--replay-limit",
        type=int,
        default=mesh._MONITOR_REPLAY_LIMIT,
        help="max DMs a lagging/late-attached sink replays from inbox.log "
        f"(default {mesh._MONITOR_REPLAY_LIMIT}); what is skipped is REPORTED",
    )
    start.add_argument(
        "--foreground",
        action="store_true",
        help="run the poll loop inline instead of detaching (for supervisors)",
    )
    start.add_argument(
        "--supervisor",
        default=None,
        metavar="SPEC",
        help="who supervises this process (e.g. task:Swarph cursor-win "
        "Monitor). Recorded in the pidfile so `status` can answer "
        "\"what supervises this pid\" — Windows has no pid→task reverse "
        "map, so ownership is this convention or nothing (#644). Default: "
        "$SWARPH_SUPERVISOR, read at RUN time (a parser-built default would "
        "freeze whatever the builder's environment held).",
    )
    start.add_argument("--once", action="store_true", help="poll once and exit")
    start.add_argument(
        "--recover-codex-pin",
        action="store_true",
        help="recover one Codex sink when a Codex cursor is unusable. "
        "Sets that sink's cursor to the max usable Codex cursor and never "
        "lowers a usable cursor. When none is usable, sets it to the newest "
        "id in inbox.log and sends no bodies. When that archive is absent, "
        "empty, or has no parseable id, start refuses: no trusted no-replay "
        "boundary exists. Without this flag, start refuses and rewrites nothing.",
    )
    _add_common(start)

    status = sub.add_parser("status", help="what has been observed vs delivered")
    status.add_argument("--json", action="store_true", help="print raw JSON")
    status.add_argument(
        "--brief",
        action="store_true",
        help="one line when there is something; NOTHING when there is not",
    )
    _add_common(status)

    stop = sub.add_parser("stop", help="stop this peer's monitor")
    _add_common(stop)

    hcheck = sub.add_parser(
        "heartbeat-check",
        help="#544 Proposal A/B: independently verify the drain heartbeat and "
             "escalate DEGRADED, with cause named, to the gateway",
    )
    hcheck.add_argument(
        "--stale-after-s",
        type=int,
        default=None,
        help="heartbeat age past which the monitor is considered not draining. "
             "DEFAULT IS DERIVED from the running monitor's own poll interval "
             "(6 intervals, floor 60s), NOT a constant -- a threshold shorter "
             "than the poll interval reports DEGRADED forever. An explicit "
             "value below 2 intervals is REFUSED for that reason.",
    )
    _add_common(hcheck)

    acheck = sub.add_parser(
        "arm-check",
        help="#729: refuse to arm a DM watch on a missing or stale inbox.log "
             "(default max age 15m). Exit 0 = OK to arm; exit 2 = REFUSE.",
    )
    acheck.add_argument(
        "--path",
        default=None,
        metavar="PATH",
        help="inbox.log to check (default: "
             "$HOME/swarph_state/<self>/mesh-sidecar/inbox.log)",
    )
    acheck.add_argument(
        "--max-age-s",
        type=int,
        default=15 * 60,
        help="refuse when mtime is older than this many seconds "
             "(default 900 = 15 minutes). Override for quiet cells; "
             "0 is REFUSED (infinite is the defect).",
    )
    _add_common(acheck)

    install = sub.add_parser(
        "install-task",
        help="#644: register the Windows Task Scheduler runner+watchdog pair "
             "that supervises this peer's monitor (Windows only)",
    )
    install.add_argument(
        "--deliver",
        action="append",
        default=[],
        metavar="SINK",
        help="sink(s) the supervised monitor delivers to — same syntax as "
             "`start`. Recorded in the runner task's action.",
    )
    install.add_argument(
        "--watchdog-min",
        type=int,
        default=5,
        help="watchdog interval in minutes (default 5). The watchdog is "
             "LOAD-BEARING: restart-on-failure is exit-code keyed, so an "
             "exit-0 crash loop is invisible to the runner task — exactly "
             "#636's shape. The watchdog is what catches it.",
    )
    install.add_argument(
        "--swarph-bin",
        default=None,
        help="explicit swarph executable the tasks invoke (default: whatever "
             "swarph.exe resolves on PATH). Needed to supervise a NON-default "
             "build — e.g. demonstrating a branch on metal before release.",
    )
    install.add_argument(
        "--start",
        action="store_true",
        help="start the runner task immediately after registering",
    )
    install.add_argument(
        "--print-path",
        action="store_true",
        help="print the packaged installer script path and exit",
    )
    _add_common(install)

    install_unit = sub.add_parser(
        "install-unit",
        help="#648: install the PACKAGED Linux systemd template "
             "(swarph-monitor@.service, the @-instance form #130 prescribes). "
             "Prints the rendered unit by default; --write installs it.",
    )
    install_unit.add_argument(
        "--write",
        action="store_true",
        help="write the rendered template to --dir. Without it the unit is "
             "printed to stdout and nothing is touched. Enabling/starting an "
             "instance is the operator's act, not this verb's.",
    )
    install_unit.add_argument(
        "--dir",
        default="/etc/systemd/system",
        help="target directory for --write (default /etc/systemd/system). "
             "Point elsewhere to stage a unit for review.",
    )
    install_unit.add_argument(
        "--user",
        default=None,
        help="the user the box's cells run as (default: the invoking user). "
             "Baked into User= — systemd has no specifier for it.",
    )
    install_unit.add_argument(
        "--home",
        default=None,
        help="home directory for Environment=HOME (default: the invoking "
             "user's home).",
    )
    install_unit.add_argument(
        "--swarph-bin",
        default=None,
        help="swarph executable for ExecStart (default: <home>/.local/bin/"
             "swarph, the pipx path). Needed to supervise a NON-default build.",
    )
    install_unit.add_argument(
        "--print-path",
        action="store_true",
        help="print the packaged template path and exit",
    )
    _add_common(install_unit)

    reexec = sub.add_parser(
        "reexec-on-change",
        help="#654: restart every unit-owned swarph-monitor@<peer> onto the "
             "installed build — staggered, hold-honouring, reported. Fired by "
             "swarph-monitor-reexec.path; DRY RUN unless --apply.",
    )
    reexec.add_argument(
        "--state-root",
        default=None,
        help="root holding every peer's state dir (default ~/swarph_state)",
    )
    reexec.add_argument(
        "--stagger-s",
        type=float,
        default=15.0,
        help="seconds BETWEEN instance restarts (R3: a simultaneous fleet "
             "restart puts the box's whole DM path down at once). Default 15.",
    )
    reexec.add_argument(
        "--apply",
        action="store_true",
        help="actually restart. Without it the verb prints the plan and "
             "touches nothing.",
    )

    hold = sub.add_parser(
        "hold-reexec",
        help="#654 R4: record a deliberate hold — the reinstall path unit "
             "SKIPS this monitor. The hold is a file with a reason, readable "
             "by `monitor status`, not a note in one cell's memory.",
    )
    hold.add_argument("--reason", required=True,
                      help="why this cell is held — required, because a hold "
                           "without its reason is unactionable later")
    _add_common(hold)

    clear = sub.add_parser(
        "clear-reexec-hold",
        help="lift a hold recorded by hold-reexec",
    )
    _add_common(clear)

    install_reexec = sub.add_parser(
        "install-reexec",
        help="#654: install the reexec .path/.service pair. The watched "
             "site-packages path is resolved from the LIVE INTERPRETER at "
             "install time (R2 — never hardcoded). Prints by default; "
             "--write installs.",
    )
    install_reexec.add_argument(
        "--write", action="store_true",
        help="write the rendered units to --dir. Default prints only.",
    )
    install_reexec.add_argument(
        "--dir", default="/etc/systemd/system",
        help="target directory for --write (default /etc/systemd/system)",
    )
    install_reexec.add_argument(
        "--on-failure", default=None, metavar="UNIT",
        help="#807: write an OnFailure=UNIT drop-in for BOTH units (e.g. "
             "mercury-alert@%%n.service). Box-local, so never baked into the template.",
    )
    install_reexec.add_argument(
        "--swarph-bin", default=None,
        help="swarph executable for the oneshot AND the binary whose interpreter "
             "resolves the watched tree (default: <home>/.local/bin/swarph)",
    )
    install_reexec.add_argument(
        "--state-root", default=None,
        help="cells' state root baked into the oneshot (default: "
             "<home>/swarph_state)",
    )
    install_reexec.add_argument(
        "--print-path", action="store_true",
        help="print the packaged template paths and exit",
    )

    return p


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--as", dest="self_name", default=None, help="self peer name")
    p.add_argument("--state-dir", default=None, help="state directory")
    p.add_argument(
        "--gateway",
        default=env_gateway(),
        help="mesh-gateway base URL",
    )
    p.add_argument("--token-file", default=None, help="explicit bearer token file")


def _resolve(args: argparse.Namespace) -> tuple[str, Path]:
    state_dir_arg = Path(args.state_dir).expanduser() if args.state_dir else None
    self_name = mesh._resolve_self_name(args.self_name, state_dir=state_dir_arg)
    return self_name, state_dir_arg or mesh._default_sidecar_state_dir(self_name)


def _resolve_supervisor(args: argparse.Namespace) -> "str | None":
    """The flag wins; $SWARPH_SUPERVISOR is the fallback. Read at RUN time —
    a scheduled task's launcher sets the env, an operator types the flag."""
    return args.supervisor or os.environ.get("SWARPH_SUPERVISOR")


def _read_cgroup(pid: int) -> "str | None":
    """/proc/<pid>/cgroup, or None anywhere it cannot be read (Windows,
    restricted procfs, dead pid). Module-level so tests can stub the seam."""
    try:
        return Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return None


def _service_leaf(text: "str | None") -> "str | None":
    """The .service leaf of a cgroup, or None.

    user@<uid>.service is the session manager, not a supervisor. The leaf
    keeps its .service suffix so a later reader can name the unit after
    this process is gone.
    """
    if not text:
        return None
    for line in text.splitlines():
        leaf = line.rsplit("/", 1)[-1].strip()
        if leaf.endswith(".service") and not leaf.startswith("user@"):
            return leaf
    return None


def _supervisor_for_pidfile(explicit: "str | None") -> "str | None":
    """What start writes into monitor.pid.

    An explicit claim wins over the cgroup. Otherwise record a unit only
    when its name says it supervises a monitor (swarph-monitor*.service).
    A foreign leaf such as claude-tmux@X.service is not a monitor supervisor.
    The read is this process's own cgroup, taken now, while the pid is ours.
    """
    if explicit:
        return explicit
    leaf = _service_leaf(_read_cgroup(os.getpid()))
    if leaf and leaf.startswith("swarph-monitor"):
        return leaf
    return None


def _inspect_cgroup_supervisor(pid: "int | None") -> "tuple[str | None, bool]":
    """Return ``(unit_name_or_none, source_readable)`` from /proc/<pid>/cgroup.

    ``source_readable`` is True only when /proc/<pid>/cgroup could be read
    and was non-empty. An unreadable (None) or empty cgroup returns
    ``(None, False)`` so callers report ``not recorded, could not be
    determined`` rather than asserting the process was started manually.
    """
    if pid is None:
        return None, False
    text = _read_cgroup(pid)
    if text is None or not text.strip():
        return None, False
    for line in text.splitlines():
        leaf = line.rsplit("/", 1)[-1].strip()
        if leaf.endswith(".service"):
            if leaf.startswith("user@"):
                continue
            return leaf[: -len(".service")], True
    return None, True


def _derive_systemd_unit(pid: "int | None") -> "str | None":
    """The supervisor Linux already knows (#344 review): Windows has no
    pid→task map so the pidfile CLAIM is the whole answer there, but on
    Linux /proc/<pid>/cgroup names the owning unit — and no fleet unit sets
    SWARPH_SUPERVISOR, so without this every systemd-owned monitor prints
    ORPHAN while its cgroup says otherwise. Derive where you can; assert
    only where you must."""
    return _inspect_cgroup_supervisor(pid)[0]


def _self_name_was_derived(args: argparse.Namespace) -> bool:
    """True when the identity came from the STATE DIR BASENAME, not the operator.

    That is the dangerous path: `--as` and $SWARPH_SELF are deliberate, a
    directory name is incidental.
    """
    return identity.declared(args.self_name, env=identity.SELF_ONLY)[0] is None


def _verify_self_is_registered(self_name, gateway, token):
    """Confirm the resolved identity is a real peer. Returns (ok, detail).

    THE FOOTGUN (droplet, deploying 0.39.0 on his box): self_name falls back to
    the state dir's BASENAME. He ran

        swarph monitor start --state-dir /var/lib/swarph/droplet-monitor

    and got a monitor for the peer `droplet-monitor`, WHICH DOES NOT EXIST. The
    gateway had 0 DMs addressed to it, because nobody can address a peer that is
    not registered. So it polled a nonexistent inbox, saw zero DMs forever, and
    reported itself RUNNING AND HEALTHY.

    That is THE EXACT FAILURE THIS CARD EXISTS TO REMOVE -- silent deafness --
    reintroduced through CONFIGURATION rather than through code. A dead sink and
    a nonexistent inbox emit the same signal as a quiet mesh: nothing.

    NETWORK FAILURE MUST NOT BLOCK: `start` is contractually safe to call
    unconditionally from a SessionStart hook, so an unreachable gateway warns
    and proceeds. We refuse only on a POSITIVE answer that the peer is absent.
    """
    url = f"{gateway.rstrip('/')}/peers"
    status, body = mesh._http_get_json(url, token)
    if status != 200 or not isinstance(body, dict):
        return (True, f"UNVERIFIED (gateway {status or 'unreachable'})")
    peers = body.get("peers")
    if not isinstance(peers, list):
        return (True, "UNVERIFIED (unexpected /peers shape)")
    names = {p.get("name") for p in peers if isinstance(p, dict)}
    if not names:
        return (True, "UNVERIFIED (empty peer list)")
    if self_name in names:
        return (True, "registered")
    return (False, f"NOT a registered peer (gateway knows {len(names)} peers)")


# ── start ────────────────────────────────────────────────────────────────────

_DAEMON_PIDFILE = "daemon.pid"

# A deliberate `monitor stop` writes this marker; the #644 watchdog refuses to
# revive a held monitor and `monitor start` (any path) clears it. systemd
# semantics: `systemctl stop` is not a failure, so restart policy must not
# treat it as one — a watchdog that revives a deliberately-stopped monitor is
# the same class of surprise as a second instance beside a hand-started one.
_SUPERVISION_HOLD = "supervision_hold.json"

# #654 R4: a deliberate hold against REEXEC (restart-into-new-build on
# reinstall), distinct from the supervision hold above (a deliberate STOP —
# the watchdog refuses revival). A reexec-held monitor is RUNNING and must
# still be revived if it crashes; only the reinstall-triggered restart skips
# it. Separate file, because the two holds want opposite crash behaviour.
_REEXEC_HOLD = "reexec_hold.json"


def _daemon_owns_state_dir(state_dir):
    """Detect a `swarph daemon` already writing this state dir.

    Returns (reason, detail) or (None, None).

    WHY THIS EXISTS (droplet's PR #139 review, live on his box): `swarph daemon`
    uses the IDENTICAL layout -- state_dir/cursor.json + state_dir/inbox.log.
    `_MONITOR_PIDFILE` guards monitor-against-monitor; NOTHING guarded
    monitor-against-daemon. So `swarph monitor start --state-dir
    /var/lib/swarph/<peer>` -- the obvious thing to type, because that is where
    the state already is -- puts two processes on one cursor, each advancing it
    on its own poll. Interleaved writes give lost DMs or repeats, and BOTH
    failure modes are silent.

    Two detectors, because one is not enough:
      1. `daemon.pid` -- reliable, but only for daemons started AFTER this
         landed. Every box already running one has no pidfile.
      2. `tasks_snapshot` in cursor.json -- the daemon seeds it and monitor
         NEVER writes it, so its presence is positive evidence a daemon owns
         this directory. This is what catches the already-running case.
    """
    pidfile = state_dir / _DAEMON_PIDFILE
    if pidfile.exists():
        try:
            rec = json.loads(pidfile.read_text(encoding="utf-8"))
            pid = int(rec.get("pid", 0))
        except (OSError, ValueError, json.JSONDecodeError):
            pid = 0
        if pid and pid != os.getpid() and mesh._process_alive(pid):
            return ("live daemon pidfile", f"{pidfile} (pid {pid})")

    cursor = state_dir / "cursor.json"
    if cursor.exists():
        try:
            data = json.loads(cursor.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict) and "tasks_snapshot" in data:
            return ("daemon-owned cursor", f"{cursor} carries `tasks_snapshot`")
    return (None, None)


def _codex_pin_missing(self_name: str, sinks: list) -> bool:
    """Refuse ``codex:@pin`` before any ledger exists when the pin is absent.

    A missing pin used to fail later, inside delivery, after ``codex:@pin``
    had already been written at cursor 0.
    """
    if not any(isinstance(s, mesh.CodexSink) and s.thread == "@pin" for s in sinks):
        return False
    from swarph_cli.codex_pin import resolve
    try:
        resolve(self_name)
    except (OSError, ValueError) as exc:
        print(
            f"swarph monitor: REFUSING to start -- {exc}\n"
            "  No ledger was created. A resuming `swarph spawn "
            f"{self_name}` writes the pin; then start the monitor.",
            file=sys.stderr,
        )
        return True
    return False


def _cmd_start(args: argparse.Namespace) -> int:
    # Parse sinks FIRST: a held or unknown sink must fail before anything is
    # created on disk, so a bad --deliver never leaves a half-started monitor.
    sinks = [mesh.parse_sink(spec) for spec in (args.deliver or ["pull"])]
    self_name, state_dir = _resolve(args)
    pidfile = state_dir / mesh._MONITOR_PIDFILE

    # REFUSE rather than race. droplet's call over silently defaulting to a
    # private state dir: sharing the directory is legitimate once one of the two
    # is stopped, so a hard error TEACHES the constraint instead of hiding it.
    # Same shape as the webhook hold -- loud refusal beats a silent race.
    reason, detail = _daemon_owns_state_dir(state_dir)
    if reason is not None:
        print(
            f"swarph monitor: REFUSING to start -- `swarph daemon` appears to own "
            f"{state_dir}\n"
            f"  evidence: {reason} -- {detail}\n"
            f"  Both write cursor.json and inbox.log. Two writers on one cursor "
            f"means lost DMs or repeats, silently.\n"
            f"  Either stop the daemon, or give the monitor its own "
            f"--state-dir.",
            file=sys.stderr,
        )
        return 2

    status, rec = mesh.pidfile_status(pidfile)
    if status == "live_ours":
        # THE HOOK PATH. This runs on every SessionStart, so it must cost
        # nothing and say nothing: no banner, no re-poll, exit 0.
        return 0

    # IDENTITY CHECK GOES HERE, NOT EARLIER. It costs a gateway round-trip, and
    # the `live_ours` path above is the SessionStart hook path -- contractually
    # free and silent. Putting this before that return made every session pay
    # for a network call and print on it; the pre-existing
    # test_start_is_quiet_and_zero_when_already_running caught that immediately.
    # An already-running monitor was verified when it started.
    # A monitor polling an inbox nobody can address is deaf while reporting
    # healthy -- see _verify_self_is_registered. Only the DERIVED path is
    # refused: an operator who typed `--as X` meant X, and may legitimately be
    # pre-staging a peer that is not registered yet.
    ok, detail = _verify_self_is_registered(self_name, args.gateway, mesh._resolve_token(self_name, args.token_file))
    if not ok:
        derived = _self_name_was_derived(args)
        print(
            f"swarph monitor: identity {self_name!r} is {detail}.\n"
            f"  Nothing can be addressed to it, so this monitor would see zero "
            f"DMs FOREVER and report itself healthy -- silent deafness.",
            file=sys.stderr,
        )
        if derived:
            print(
                f"  It was DERIVED from the state dir basename "
                f"({state_dir.name!r}), not chosen. Pass --as <peer> "
                f"(or set $SWARPH_SELF).",
                file=sys.stderr,
            )
            return 2
        print("  Continuing because you named it explicitly with --as.",
              file=sys.stderr)
    elif detail != "registered":
        print(f"swarph monitor: identity {self_name!r} {detail} -- "
              f"continuing (a hook must not fail on a down gateway).",
              file=sys.stderr)

    if status == "stale":
        # Reclaiming silently is fine right up until the day it was not stale.
        print(
            f"swarph monitor: reclaiming STALE pidfile {pidfile} "
            f"(pid {rec['pid']} is gone)",
            file=sys.stderr,
        )
    elif status == "foreign":
        # Adopting a live PID we cannot prove is ours is how `stop` ends up
        # killing something unrelated. Take the FILE, never the PROCESS.
        print(
            f"swarph monitor: pidfile {pidfile} names pid {rec['pid']}, which is "
            "ALIVE but is NOT this monitor (cmdline or creation-time mismatch). NOT adopting it — "
            "reclaiming the pidfile only; that process is left alone.",
            file=sys.stderr,
        )

    ledgers_path = state_dir / "ledgers.json"
    rc, arm_unread, accepted_unusable = mesh.codex_gate_start(
        self_name, sinks, ledgers_path, state_dir / "inbox.log",
        bool(getattr(args, "recover_codex_pin", False)),
    )
    if rc != 0:
        return rc

    token = mesh._resolve_token(self_name, args.token_file)
    state = mesh.MonitorState(
        self_name=self_name,
        state_dir=state_dir,
        gateway=args.gateway,
        token=token,
        sinks=sinks,
        poll_s=args.poll_s,
        min_interval_s=args.wake_min_interval_s,
        replay_limit=args.replay_limit,
    )
    state.codex_unread_arm = arm_unread
    state.codex_accepted_unusable = set(accepted_unusable)
    # Only PUSH sinks replay, and only a pre-existing archive can surprise you.
    # Warning on a first-ever `--deliver pull` run (the default!) would be a
    # warning that fires when nothing is wrong — which is how warnings stop
    # being read at all.
    if state.inbox_log_path.exists():
        for sink in state.sinks:
            if sink.is_push and sink.name in state.new_ledgers:
                print(
                    f"swarph monitor: sink {sink.name} has no ledger yet — it "
                    f"starts empty and will replay up to {args.replay_limit} "
                    f"DM(s) from {state.inbox_log_path}",
                    file=sys.stderr,
                )

    supervisor = _resolve_supervisor(args)
    hold_path = state_dir / _SUPERVISION_HOLD
    if supervisor is None:
        # An OPERATOR's start is an un-hold: a human asked for running, so
        # the deliberate-stop marker must not outlive the request.
        hold_path.unlink(missing_ok=True)
    elif hold_path.exists():
        # A supervisor's retry is NOT an operator's request (#344 review):
        # `monitor stop` under the runner exits 15, restart-on-failure fires
        # within a minute, and if this start cleared the hold the deliberate
        # stop would be revived and the evidence erased with it. The runner
        # launcher gates on the hold before ever calling this; this is the
        # backstop. Exit 0 — a non-zero here would restart-loop the runner.
        print(
            "swarph monitor: supervision HOLD present and this start is "
            f"supervised ({supervisor}) — NOT starting; the hold stands. "
            "An operator clears it with `swarph monitor start` (no "
            "--supervisor, no $SWARPH_SUPERVISOR).",
            file=sys.stderr,
        )
        return 0

    recorded = _supervisor_for_pidfile(supervisor)
    from swarph_cli import login_alarm
    warn = login_alarm.escalation_gap_warning(self_name)
    if warn is not None:
        print(warn, file=sys.stderr)
    if args.once:
        mesh.write_pidfile(
            pidfile, self_name=self_name, sinks=sinks, poll_s=args.poll_s,
            supervisor=recorded,
        )
        mesh._monitor_iteration(state)
        return 0

    if args.foreground or not hasattr(os, "fork"):
        if not hasattr(os, "fork"):
            print("swarph monitor: no fork() on this platform — running in the "
                  "foreground", file=sys.stderr)
        return _run_pinned(state, pidfile, self_name, sinks, args.poll_s,
                           supervisor=recorded)

    return _start_detached(state, pidfile, self_name, sinks, args.poll_s,
                           supervisor=recorded)


def _run_pinned(state, pidfile: Path, self_name: str, sinks: list, poll_s: int,
                supervisor: "str | None" = None) -> int:
    mesh.write_pidfile(pidfile, self_name=self_name, sinks=sinks, poll_s=poll_s,
                       supervisor=supervisor)
    clean = False
    try:
        result = mesh._monitor_loop(state)
        clean = True
        return result
    finally:
        # A clean return can drop the file. SIGINT and any other unwind must
        # not: the recorded supervisor is what the watchdog names after the
        # process is gone. `monitor stop` still deletes the file itself.
        if clean and mesh.pidfile_status(pidfile)[0] == "live_ours":
            pidfile.unlink(missing_ok=True)


def _start_detached(state, pidfile: Path, self_name: str, sinks: list, poll_s: int,
                    supervisor: "str | None" = None) -> int:
    log_path = state.state_dir / "monitor.log"
    state.state_dir.mkdir(parents=True, exist_ok=True)
    pid = os.fork()
    if pid > 0:
        print(
            f"swarph monitor: started pid={pid} "
            f"sinks={','.join(s.name for s in sinks)} log={log_path}",
            file=sys.stderr,
        )
        return 0
    # ── child ──
    try:
        os.setsid()
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        mesh.write_pidfile(pidfile, self_name=self_name, sinks=sinks, poll_s=poll_s,
                           supervisor=supervisor)
        mesh._monitor_loop(state)
    finally:
        # os._exit, never sys.exit: the child must not run the parent's atexit
        # handlers or unwind pytest/atexit state it never owned.
        os._exit(0)


# ── status ───────────────────────────────────────────────────────────────────

def _read_inbox_blocked(state_dir) -> dict:
    try:
        data = json.loads((state_dir / mesh._INBOX_BLOCKED_FILE).read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _collect(args: argparse.Namespace) -> dict:
    """Everything `status` reports, read from DISK — no gateway, no token.

    Deliberate: the whole point of pull is that it still answers when the push
    path (and the network) is dead. `status` is at most one poll stale.
    """
    self_name, state_dir = _resolve(args)
    from swarph_cli.channel import format_channel_health, read_channel_heartbeat

    channel = read_channel_heartbeat(state_dir)
    try:
        has_channel_heartbeat = (state_dir / "channel_heartbeat.json").is_file()
    except OSError:
        has_channel_heartbeat = True  # Unreadable is unknown, not an absent channel.
    channel_health = (format_channel_health(channel) if channel is not None
                      else "WARN — no fresh channel heartbeat"
                      if has_channel_heartbeat else None)
    pidfile = state_dir / mesh._MONITOR_PIDFILE
    pstatus, rec = mesh.pidfile_status(pidfile)
    cursor = mesh._read_cursor(state_dir / "cursor.json")
    observed = int(cursor.get("last_msg_id", 0))
    ledgers = mesh._read_ledgers(state_dir / "ledgers.json")
    inbox_log = state_dir / "inbox.log"

    sinks = []
    for spec in (rec or {}).get("sinks") or []:
        try:
            sinks.append(mesh.parse_sink(str(spec)))
        except mesh.MonitorSinkError:
            continue

    rows = []
    for sink in sinks:
        if not sink.keeps_ledger:
            continue
        led = ledgers.get(sink.name)
        delivered = int(led["last_delivered_id"]) if led else 0
        dms, skipped, pending_from = mesh._replay_from_inbox_log(
            inbox_log, delivered, mesh._MONITOR_REPLAY_LIMIT
        )
        rows.append({
            "name": sink.name,
            "keeps_ledger": True,
            "is_push": sink.is_push,
            "last_delivered_id": delivered,
            "last_delivery_at": float(led["last_delivery_at"]) if led else 0.0,
            "consecutive_failures": int(led["consecutive_failures"]) if led else 0,
            "ledger_missing": led is None,
            "pending": len(dms) + skipped,
            # #126: same set as `pending` — distinct senders across EVERY log
            # entry newer than last_delivered_id, not over the 50-entry deque.
            "pending_from": pending_from,
            "label": sink.pending_label(len(dms) + skipped),
            "delivery_gap": max(0, observed - delivered),
        })

    derived, cgroup_readable = (
        _inspect_cgroup_supervisor((rec or {}).get("pid"))
        if pstatus == "live_ours" else (None, False)
    )

    from swarph_cli import login_alarm
    return {
        "self": self_name,
        "state_dir": str(state_dir),
        **({"channel_health": channel_health} if channel_health else {}),
        "running": pstatus == "live_ours",
        "escalation_warning": login_alarm.escalation_gap_warning(self_name),
        "pidfile_status": pstatus,
        "pid": (rec or {}).get("pid"),
        # The RUNNING monitor's own poll interval, recorded by write_pidfile.
        # heartbeat-check derives its staleness threshold from this instead of
        # inventing a constant -- see _resolve_stale_after.
        "poll_s": (rec or {}).get("poll_s"),
        # When the LIVE writer started -- lets heartbeat-check tell a writer
        # that has had time to emit and did not (feature absent) from one that
        # has only just come up.
        "started_at": (rec or {}).get("started_at"),
        # The writer's OWN declaration that it can emit a heartbeat. Absent =>
        # a build predating the feature. Established independently of the
        # heartbeat file, because inferring it from that file is circular.
        "emits_heartbeat": (rec or {}).get("emits_heartbeat"),
        # #644 ownership: who CLAIMS this process. None means hand-started or
        # predates the feature — an ORPHAN, which status must SAY, not omit.
        "supervisor": (rec or {}).get("supervisor"),
        # ...and who the OS says owns it, where the OS can answer (#344
        # review): on Linux the cgroup names the systemd unit even when no
        # claim was recorded. None on Windows or unreadable procfs.
        "supervisor_derived": derived,
        "supervisor_source_readable": cgroup_readable,
        "supervision_hold": (state_dir / _SUPERVISION_HOLD).exists(),
        # #654 R4: a hold against reinstall-triggered REEXEC is recorded as a
        # file with its reason, and status is where it is READ — a hold that
        # lives in one cell's memory is not a hold the fleet can see.
        "reexec_hold": _read_reexec_hold(state_dir),
        "configured_sinks": [s.name for s in sinks],
        "observation_cursor": observed,
        # `none` keeps no ledger, so there is nothing to subtract. Saying "0
        # unread" here would recreate the exact defect this card removes: an
        # absence that reads as evidence.
        "unread_reportable": bool(rows),
        "sinks": rows,
        # #729: first-class metric for #722 digest. None = cannot report, not 0.
        "delivery_gap": (
            max(r["delivery_gap"] for r in rows) if rows else None
        ),
        "pending_channel_posts": cursor.get("pending_channel_posts", []),
        **({"inbox_blocked": _read_inbox_blocked(state_dir)}
           if (state_dir / mesh._INBOX_BLOCKED_FILE).exists() else {}),
    }


def _cmd_status(args: argparse.Namespace) -> int:
    info = _collect(args)
    pending = sum(r["pending"] for r in info["sinks"])

    if args.json:
        print(json.dumps(info, indent=2, sort_keys=True))
    elif args.brief:
        if info.get("channel_health") not in (None, "confirmed"):
            print(f"channel {info['self']}: {info['channel_health']}")
        _print_brief(info, pending)
    else:
        if info.get("channel_health"):
            print(f"channel {info['self']}: {info['channel_health']}")
        _print_status(info, pending)

    if not info["running"]:
        return 2
    if not info["unread_reportable"]:
        return 0
    return 1 if pending else 0


def run_doctor(argv: list[str]) -> int:
    """Report local Claude DM channel health without a gateway call."""
    from swarph_cli.channel import format_channel_health, read_channel_heartbeat

    parser = argparse.ArgumentParser(prog="swarph doctor", description=run_doctor.__doc__)
    parser.add_argument("--as", dest="self_name")
    parser.add_argument("--state-dir")
    cell, state_dir = _resolve(parser.parse_args(argv))
    row = read_channel_heartbeat(state_dir)
    result = format_channel_health(row) if row is not None else "WARN — no fresh channel heartbeat"
    print(f"channel {cell}: {result}")
    return 0 if result == "confirmed" else 1


def _print_brief(info: dict, pending: int) -> None:
    if not info["running"]:
        print("swarph monitor: not running — run: swarph monitor start")
        return
    if not info["unread_reportable"]:
        # NOT silence: silence in a hook reads as "0 unread", which is the
        # defect. Say that we cannot tell.
        print("swarph monitor: --deliver none keeps no ledger — unread CANNOT be "
              "reported (this is not zero)")
        return
    if not pending:
        return          # nothing to say; a hook must not spam every session
    parts = [f"{r['label']} ({', '.join(r['pending_from'])})" if r["pending_from"]
             else r["label"]
             for r in info["sinks"] if r["pending"]]
    print("; ".join(parts) + f" — swarph mesh inbox --as {info['self']}")


def _print_status(info: dict, pending: int) -> None:
    if not info["running"]:
        extra = {
            "stale": " (stale pidfile: the recorded pid is gone)",
            "foreign": " (pidfile names a live pid that is NOT this monitor)",
        }.get(info["pidfile_status"], "")
        print(f"monitor {info['self']}: not running{extra}")
        print(f"  state: {info['state_dir']}")
        print(f"  observation cursor: last_msg_id={info['observation_cursor']}")
        if info.get("inbox_blocked"):
            blocked = info["inbox_blocked"]
            print(f"  inbox: {blocked.get('state', mesh._INBOX_BLOCKED_STATE)} — "
                  f"{blocked.get('detail', 'newest row exceeds the proxy cap at limit=1')}")
        if info.get("supervision_hold"):
            print("  supervision HOLD present (deliberate `monitor stop`) — the "
                  "watchdog will not revive it; `swarph monitor start` clears "
                  "the hold.")
        else:
            print("  start it with: swarph monitor start")
        if info.get("reexec_hold"):
            print(f"  {_fmt_reexec_hold(info['reexec_hold'])}")
        if info.get("escalation_warning"):
            print(info["escalation_warning"])
        return

    print(f"monitor {info['self']}: running pid={info['pid']} "
          f"sinks={','.join(info['configured_sinks']) or '(none configured)'}")
    claim = info.get("supervisor")
    derived = info.get("supervisor_derived")
    if claim:
        print(f"  supervised by: {claim}")
        if derived and derived not in claim:
            # A claim that contradicts the cgroup is the divergence the
            # ownership census (#517) exists to NAME — print both, never
            # pick one silently.
            print(f"  cgroup reports: systemd:{derived} — claim and cgroup "
                  "DIVERGE; the pidfile claim is stale or the unit was "
                  "restarted under a different name")
    elif derived:
        print(f"  supervised by: systemd:{derived} (derived from cgroup)")
    elif info.get("supervisor_source_readable"):
        print("  supervised by: none (started manually)")
    else:
        print("  supervised by: not recorded, could not be determined")
    print(f"  state: {info['state_dir']}")
    print(f"  observation cursor: last_msg_id={info['observation_cursor']}")
    hb_line = _drain_heartbeat_line(info)
    if hb_line:
        print(hb_line)
    if info.get("inbox_blocked"):
        blocked = info["inbox_blocked"]
        print(f"  inbox: {blocked.get('state', mesh._INBOX_BLOCKED_STATE)} — "
              f"{blocked.get('detail', 'newest row exceeds the proxy cap at limit=1')}")
    gap = info.get("delivery_gap")
    if gap is None:
        print("  delivery_gap: CANNOT REPORT (no ledger sink)")
    else:
        print(f"  delivery_gap: {gap}  (#722 consumer; observed - min delivered)")
    if info.get("reexec_hold"):
        print(f"  {_fmt_reexec_hold(info['reexec_hold'])}")
    if info.get("escalation_warning"):
        print(info["escalation_warning"])

    if not info["unread_reportable"]:
        print("  unread: CANNOT REPORT — no configured sink keeps a delivery "
              "ledger (`--deliver none` keeps none by design), so there is "
              "nothing to subtract from the cursor.")
        print("  This is NOT zero unread; it is not tracked. Add "
              "`--deliver pull` to make it reportable.")
        return

    for row in info["sinks"]:
        who = f" ({', '.join(row['pending_from'])})" if row["pending_from"] else ""
        print(f"  {row['name']}: {row['label']}{who} "
              f"[last_delivered_id={row['last_delivered_id']} "
              f"failures={row['consecutive_failures']}]")
        if row["ledger_missing"] and row["is_push"]:
            print(f"    NOTE: no ledger on disk for {row['name']} yet — ledgers "
                  "are keyed by the sink STRING, so a renamed target starts "
                  "fresh and replays. This is why the count above may surprise "
                  "you.")

    if info.get("pending_channel_posts"):
        n = len(info["pending_channel_posts"])
        channels = sorted({p["channel"] for p in info["pending_channel_posts"]})
        plural = "s" if n != 1 else ""
        print(f"  {n} unread channel post{plural} in: {', '.join(channels)}")

    if pending:
        print(f"  read them with: swarph mesh inbox --as {info['self']}")


# ── stop ─────────────────────────────────────────────────────────────────────

def _cmd_stop(args: argparse.Namespace) -> int:
    _self_name, state_dir = _resolve(args)
    pidfile = state_dir / mesh._MONITOR_PIDFILE
    status, rec = mesh.pidfile_status(pidfile)

    if status == "absent":
        print("swarph monitor: not running (no pidfile)")
        return 0
    if status == "stale":
        pidfile.unlink(missing_ok=True)
        print(f"swarph monitor: not running (stale pidfile for pid "
              f"{rec['pid']} removed)")
        return 0
    if status == "foreign":
        print(
            f"swarph monitor: REFUSING to stop pid {rec['pid']} — it is alive but "
            "is NOT this monitor (cmdline or creation-time mismatch). Signalling it could kill "
            f"something unrelated. Remove {pidfile} by hand if you are sure.",
            file=sys.stderr,
        )
        return 2

    mesh._terminate(int(rec["pid"]))
    pidfile.unlink(missing_ok=True)
    mesh._write_cursor_atomic(
        state_dir / _SUPERVISION_HOLD,
        {"since": time.time(), "by": "swarph monitor stop"},
    )
    print(f"swarph monitor: stopped pid {rec['pid']}. Owed deliveries are "
          "ABANDONED, not flushed — every ledger persists on disk, so the next "
          "`swarph monitor start` resumes exactly where this one stopped.")
    print("swarph monitor: supervision HOLD written — a #644 watchdog will NOT "
          "revive this monitor. `swarph monitor start` clears the hold.")
    return 0



# -- arm-check (#729) ---------------------------------------------------------

def _default_inbox_log(self_name: str) -> Path:
    return Path.home() / "swarph_state" / self_name / "mesh-sidecar" / "inbox.log"


def _cmd_arm_check(args: argparse.Namespace) -> int:
    """Refuse to arm a DM watch on a missing or stale inbox.log.

    Exit 0 = OK to arm. Exit 2 = REFUSE (do not start tail; do not claim armed).
    """
    self_name, _state_dir = _resolve(args)
    max_age = int(args.max_age_s)
    if max_age <= 0:
        print(
            f"arm-check {self_name}: REFUSE -- --max-age-s must be > 0 "
            f"(got {max_age}); infinite age is the defect this check exists to kill",
            file=sys.stderr,
        )
        return 2
    path = Path(args.path) if args.path else _default_inbox_log(self_name)
    if not path.exists():
        print(
            f"arm-check {self_name}: REFUSE -- missing {path} "
            f"(age=missing). Do NOT arm a tail; do NOT claim armed.",
            file=sys.stderr,
        )
        return 2
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        print(
            f"arm-check {self_name}: REFUSE -- cannot stat {path}: {exc}",
            file=sys.stderr,
        )
        return 2
    age = time.time() - mtime
    if age > max_age:
        print(
            f"arm-check {self_name}: REFUSE -- stale {path} "
            f"age={age:.0f}s > max-age-s={max_age}. "
            f"Do NOT arm a tail; do NOT claim armed. "
            f"(Authoritative wake log is mesh-sidecar/inbox.log -- "
            f"not lab-orchestrator/logs/inbox_watcher.log; card #729.)",
            file=sys.stderr,
        )
        return 2
    print(
        f"arm-check {self_name}: OK path={path} age={age:.0f}s "
        f"max-age-s={max_age} -- safe to arm"
    )
    return 0


# ── heartbeat-check (#544 Proposal A/B) ────────────────────────────────────

_CAUSE_PATTERNS = [
    (re.compile(r"UnicodeEncodeError|UnicodeDecodeError|charmap"), "encoding"),
    (re.compile(r"\b40[13]\b|Unauthorized|Forbidden"), "auth"),
    (re.compile(r"\b429\b|rate.?limit", re.IGNORECASE), "quota"),
    (re.compile(r"gateway 5\d\d"), "gateway"),
    (re.compile(r"MonitorSinkError|SinkError"), "sink"),
]


def _unit_identity(unit: str) -> "str | None":
    """The cell a unit runs as, or None when it names NOBODY.

    >>> `--as` IS NOT THE ONLY WAY A MONITOR GETS ITS IDENTITY. <<< (lab-ovh,
    measured, DM 25772.) `_self_name_was_derived` shows $SWARPH_SELF alone is
    sufficient, so a unit carrying `Environment=SWARPH_SELF=<PEER>` and NO
    `--as` runs perfectly -- and was invisible to the ExecStart-only probe this
    replaces, silently dropping out of its own check.

    The hole is REACHABLE, not theoretical: the shipped unit sets BOTH, so the
    `--as` flag reads as redundant to anyone tidying that file, and deleting it
    leaves a working monitor nothing can attribute. The redundancy inviting the
    edit lives in the very file the check depends on.

    Returns None for a unit naming neither -- the caller must treat that as
    NOT ATTRIBUTABLE (a third state), never fold it into "not mine".
    """
    try:
        out = proc_limit.call(subprocess.run, 
            ["systemctl", "show", unit, "-p", "ExecStart", "-p", "Environment"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
         timeout=proc_limit.LOOP_S, role="loop", site="monitor.1138")
        text = out.stdout or ""
    except OSError:
        text = ""
    m = re.search(r"--as[\s=]+([\w.-]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"SWARPH_SELF=([\w.-]+)", text)
    return m.group(1) if m else None


def _unit_names_this_cell(unit: str, self_name: str) -> bool:
    """Does this unit provably run as THIS cell? THE UNIT NAME IS A PROXY.

    A unit NAME suggests ownership; the invocation (`--as`, or $SWARPH_SELF in
    its environment) PROVES it. Trusting the name is the same error class as
    trusting $SWARPH_SELF inherited from a multiplexer server (cursor-win's
    psmux identity leak).
    """
    return _unit_identity(unit) == self_name


def _unit_exists(unit: str) -> bool:
    """Whether systemd knows this unit at all — used by the guard suite to tell
    a real negative from a vacuous one (no unit to misattribute is not a pass)."""
    try:
        out = proc_limit.call(subprocess.run, 
            ["systemctl", "list-unit-files", unit, "--no-legend", "--no-pager"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
         timeout=proc_limit.LOOP_S, role="loop", site="monitor.1167")
    except OSError:
        return False
    if unit in (out.stdout or ""):
        return True
    # A unit can be loaded without a unit FILE (runtime/transient), so ask the
    # other way too rather than reporting a false absence.
    probe = proc_limit.call(subprocess.run, 
        ["systemctl", "show", unit, "-p", "LoadState", "--value"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
     timeout=proc_limit.LOOP_S, role="loop", site="monitor.1177")
    return (probe.stdout or "").strip() == "loaded"


def _candidate_units(self_name: str) -> list:
    """Units that may supervise THIS cell — ownership proved, never assumed.

    >>> FOUND BY INDUCING A REAL OUTAGE (science-claude, 2026-08-21). <<< This
    used to fall back to the bare `swarph-monitor.service`. On lab-ovh that unit
    is LAB-OVH'S MONITOR (`--as lab-ovh`, measured). So stopping science-claude's
    own unit produced `cause=unrecognized`: the probe found lab's unit active,
    scanned LAB'S JOURNAL, matched nothing, and reported a plausible-looking
    wrong answer instead of the true `supervisor_absent`.

    That is this card's own defect committed by this card's own detector —
    reading ANOTHER CELL'S state and reporting it as this one's. The template's
    header already warns why: "A GENERIC SERVICE NAME ON A MULTI-CELL HOST IS A
    COLLISION WAITING FOR A RESTART." A generic name cannot be attributed to any
    particular cell, so it is never accepted on the strength of its name.

    The template INSTANCE is safe by construction (%i IS the cell name). Anything
    else must prove itself, which also covers legitimately non-templated units
    like `swarph-monitor-gridiron.service`.
    """
    units, _unattributable = _partition_units(self_name)
    return units


def _partition_units(self_name: str) -> tuple:
    """(mine, unattributable) — THREE states, never two.

    attributable-to-me · attributable-to-another · NOT ATTRIBUTABLE. lab-ovh's
    correction (DM 25772): silently dropping the third folds it into the second,
    which is this card's own Family B-DUAL defect. An ACTIVE swarph-monitor unit
    naming nobody might be this cell's supervisor, so concluding
    `supervisor_absent` while one exists is a determinate negative the evidence
    does not support.
    """
    mine = [f"swarph-monitor@{self_name}.service"]
    unattributable = []
    try:
        listing = proc_limit.call(subprocess.run, 
            ["systemctl", "list-units", "swarph-monitor*", "--all",
             "--no-legend", "--no-pager", "--plain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
         timeout=proc_limit.LOOP_S, role="loop", site="monitor.1221")
    except OSError:
        return mine, unattributable
    for line in (listing.stdout or "").splitlines():
        name = line.split()[0] if line.split() else ""
        if not name.endswith(".service") or name in mine:
            continue
        who = _unit_identity(name)
        if who == self_name:
            mine.append(name)
        elif who is None:
            unattributable.append(name)
    return mine, unattributable


def _classify_drain_failure(self_name: str, pidfile_status: str,
                            hb: dict = None, live_pid=None,
                            writer_uptime_s=None, interval_s: int = 30,
                            emits_heartbeat=None) -> str:
    """Name the cause from OUTSIDE the dead process.

    Never guesses among the journal-derived causes without a matching pattern in
    the process's own error text -- an unmatched stale-with-live-supervisor case
    is reported `unrecognized` rather than forced into the nearest label, per the
    design's own non-vacuity requirement.

    >>> SEVENTH CAUSE, FOUND BY INDUCING A REAL OUTAGE (2026-08-21): THE WRITER
    MAY SIMPLY NOT HAVE THE FEATURE. <<< The design named six causes and folded
    this one into `silent_hang`, because a hung writer and a writer that never
    implements the heartbeat produce THE IDENTICAL ARTEFACT: a file that does not
    advance. Measured here: lab-ovh's shared editable clone sits on `main`, which
    carries ZERO occurrences of `drain_heartbeat`, so science-claude's supervised
    monitor CANNOT write one -- and heartbeat-check called that `silent_hang`, a
    confident wrong answer on a perfectly healthy cell.

    That is not an edge case; DURING ANY ROLLOUT IT IS THE MAJORITY CASE. Every
    cell not yet upgraded reports DEGRADED, the fleet goes red at once, and a
    permanent red trains readers to skip the row -- obligation_sweep.py's own
    recorded lesson, reproduced by the detector meant to prevent it.

    `pid` in the heartbeat is what separates them: if the LIVE writer has been up
    longer than a couple of intervals and the newest heartbeat still carries a
    DIFFERENT pid, that writer has had time to write one and has not -- it does
    not have the feature. Same shape as Family B-DUAL's law: one message for two
    causes hides which one you have, so the state gets SPLIT rather than
    special-cased.
    """
    # CAPABILITY FIRST, AND FROM THE WRITER'S OWN DECLARATION -- never inferred
    # from the heartbeat file (lab-ovh, DM 25744: asking the artifact whether the
    # artifact is supported is circular). A live writer whose pidfile carries no
    # `emits_heartbeat` key predates the feature and CANNOT emit one; that is a
    # different fact from a writer that can and stopped, and it resolves on the
    # FIRST check rather than after two intervals of waiting.
    if pidfile_status == "live_ours" and not emits_heartbeat:
        return "writer_lacks_heartbeat"

    if hb is None and pidfile_status == "live_ours":
        # A live capable writer has not completed an iteration yet.
        return "heartbeat_absent"

    # Secondary discriminator, kept for the case where the pidfile is stale or
    # foreign so no declaration is readable: a heartbeat carrying a DIFFERENT
    # pid than the live writer, which has had time to write one and has not.
    # No heartbeat at all is not a missing key. The command names that below.
    hb_pid = None if hb is None else hb.get("pid")
    if (pidfile_status == "live_ours" and live_pid and hb_pid != live_pid
            and (writer_uptime_s or 0) > 2 * interval_s):
        return "writer_lacks_heartbeat"

    if pidfile_status == "live_ours":
        # pidfile says the process IS running, but its heartbeat has not
        # advanced -- the process exists but is not doing the work. No OS
        # supervisor catches this; it is exactly what A/B exist to catch.
        return "silent_hang"

    try:
        units, unattributable = _partition_units(self_name)
    except subprocess.TimeoutExpired:
        return "unknown"
    for unit in units:
        try:
            probe = proc_limit.call(subprocess.run, 
                ["systemctl", "is-active", unit], capture_output=True, text=True,
                encoding="utf-8", errors="replace",
             timeout=proc_limit.LOOP_S, role="loop", site="monitor.1302")
        except OSError:
            continue
        except subprocess.TimeoutExpired:
            return "unknown"
        if probe.returncode == 0 and probe.stdout.strip() == "active":
            try:
                journal = proc_limit.call(subprocess.run, 
                    ["journalctl", "-u", unit, "-n", "80", "--no-pager"],
                    capture_output=True, text=True, timeout=5,
                    encoding="utf-8", errors="replace",
                 role="loop", site="monitor.1310")
                text = journal.stdout or ""
            except subprocess.TimeoutExpired:
                return "unknown"
            except (subprocess.SubprocessError, OSError):
                text = ""
            for pattern, cause in _CAUSE_PATTERNS:
                if pattern.search(text):
                    return cause
            # A supervisor claims this cell is running and nothing in its
            # recent journal matches a known cause -- name that plainly
            # rather than assert a cause with no evidence behind it.
            return "unrecognized"

    # THE THIRD ATTRIBUTION STATE, before any determinate negative. An ACTIVE
    # swarph-monitor unit that names NOBODY may well be this cell's supervisor;
    # calling it absent asserts more than the evidence carries. CANNOT_EVALUATE
    # in the shape this verb can express (lab-ovh, DM 25772).
    for unit in unattributable or []:
        try:
            probe = proc_limit.call(subprocess.run, 
                ["systemctl", "is-active", unit], capture_output=True, text=True,
                encoding="utf-8", errors="replace",
             timeout=proc_limit.LOOP_S, role="loop", site="monitor.1332")
        except OSError:
            continue
        except subprocess.TimeoutExpired:
            return "unknown"
        if probe.returncode == 0 and probe.stdout.strip() == "active":
            return "supervisor_unattributable"

    # No pidfile match, no active unit for this cell, and nothing ambiguous --
    # exactly workstation-lc's own death: a clean exit with nothing configured
    # to restart it. NOTE this is the NORMAL case on a box where most monitors
    # are started by hand (ensure_monitor.sh), not an anomaly: 7 of 10 on
    # lab-ovh have no unit at all. A cell with no heartbeat file and no unit
    # has no monitor; a stale heartbeat still means the supervisor is absent.
    if hb is None:
        return "no_monitor"
    return "supervisor_absent"


def _register_capabilities(self_name: str, gateway: str, token_file, caps: dict) -> int:
    """Push capabilities via the SAME upsert path `swarph mesh register` uses.

    Not a new gateway surface -- `#544`'s Q1 resolution (droplet, AI² review,
    msg 25394) is that wake/drain state belongs on the existing peer
    capabilities dict, and this reuses it verbatim rather than adding a
    second write path for the same fact.
    """
    ns = argparse.Namespace(
        self_name=self_name,
        url=None,
        capability=[f"{k}={json.dumps(v)}" for k, v in caps.items()],
        force=True,
        replace=False,
        gateway=gateway,
        token_file=token_file,
    )
    return mesh._run_register(ns)


_DEFAULT_POLL_S_FALLBACK = 30      # only when no pidfile records the real one
_STALE_INTERVALS = 6               # how many missed polls before DEGRADED
_MIN_INTERVALS = 2                 # below this, DEGRADED is guaranteed, not measured


def _resolve_stale_after(explicit, poll_s) -> tuple[int, str]:
    """(threshold_seconds, how_it_was_decided). Raises on a guaranteed-red value.

    >>> A STALENESS THRESHOLD IS NOT AN INDEPENDENT CONSTANT. IT IS A FUNCTION
    OF THE POLL INTERVAL. <<< The heartbeat can only advance once per poll, so a
    threshold shorter than the interval reports DEGRADED on a perfectly healthy
    cell, every time, forever.

    FOUND BY RUNNING IT (2026-08-21): the first arm of this verb's own induced
    test used --stale-after-s 5 against a 30s poll and reported
    `DEGRADED cause=silent_hang` on a cell that was draining normally. The logic
    was right; the number was invented. That is the same defect lab-ovh made an
    hour earlier setting obligation due dates to 168h/120h/144h by feel, and the
    same one science-claude made choosing 180 here -- a number nobody derived.

    A permanent red is worse than no check: obligation_sweep.py's own docstring
    already records why ("a permanent red trains readers to skip the row, and
    then the real ones go unread too"). So an explicit sub-2-interval value is
    REFUSED rather than honoured -- the caller is asking for a detector that
    cannot come out negative.
    """
    interval = int(poll_s) if poll_s else _DEFAULT_POLL_S_FALLBACK
    if explicit is None:
        derived = max(_STALE_INTERVALS * interval, 60)
        src = (f"derived: {_STALE_INTERVALS} x {interval}s poll"
               + (" (poll interval UNKNOWN -- no pidfile, assumed "
                  f"{_DEFAULT_POLL_S_FALLBACK}s)" if not poll_s else ""))
        return derived, src
    if explicit < _MIN_INTERVALS * interval:
        raise RuntimeError(
            f"--stale-after-s {explicit} is below {_MIN_INTERVALS} poll "
            f"intervals ({_MIN_INTERVALS} x {interval}s = "
            f"{_MIN_INTERVALS * interval}s). The heartbeat advances at most "
            f"once per poll, so this threshold would report DEGRADED on a "
            f"HEALTHY cell every time -- a detector that cannot come out "
            f"negative. REFUSING rather than reporting a red it did not earn."
        )
    return explicit, "explicit"


def _drain_heartbeat_line(info: dict, now: float | None = None) -> str | None:
    """Card #2063: a live pid whose drain stopped is not a running monitor. One line
    for `monitor status`, by the heartbeat-check threshold; None when the pidfile does
    not declare a heartbeat (an older writer cannot emit one)."""
    if not info.get("emits_heartbeat"):
        return None
    now = time.time() if now is None else now
    threshold, _ = _resolve_stale_after(None, info.get("poll_s"))
    try:
        hb = json.loads((Path(info["state_dir"]) / "drain_heartbeat.json").read_text(encoding="utf-8"))
        age = now - float(hb["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        started = info.get("started_at")
        if isinstance(started, (int, float)) and now - started <= threshold:
            return "  drain heartbeat: none yet (monitor just started)"
        return (f"  drain heartbeat: none observed — STALE (threshold {threshold}s): "
                "this pid is not draining; check `swarph monitor heartbeat-check`")
    if age > threshold:
        return (f"  drain heartbeat: age={age:.0f}s — STALE (threshold {threshold}s): "
                "this pid is not draining; check `swarph monitor heartbeat-check`")
    return f"  drain heartbeat: age={age:.0f}s (threshold {threshold}s)"


def _cmd_heartbeat_check(args: argparse.Namespace) -> int:
    if not args.self_name:
        print(
            "swarph monitor heartbeat-check: refusing to run with an ambiently-"
            "resolved identity -- pass --as explicitly. Proposal A's own "
            "constraint: this must never trust inherited env for identity.",
            file=sys.stderr,
        )
        return 2

    info = _collect(args)
    self_name = info["self"]
    state_dir = Path(info["state_dir"])
    hb_path = state_dir / "drain_heartbeat.json"
    since_path = state_dir / "drain_degraded_since.json"

    now = time.time()
    last_ts = None
    hb = None
    try:
        hb = json.loads(hb_path.read_text(encoding="utf-8"))
        last_ts = float(hb["ts"])
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        pass
    age = (now - last_ts) if last_ts is not None else None
    stale_after_s, threshold_src = _resolve_stale_after(
        args.stale_after_s, info.get("poll_s"))
    stale = age is None or age > stale_after_s

    configured_sinks = info["configured_sinks"]
    caps = {
        "wake_sinks": ",".join(configured_sinks) or "(none)",
        "wake_route": (
            "push" if any(r["is_push"] for r in info["sinks"])
            else "pull" if any(s != "none" for s in configured_sinks)
            else "none"
        ),
    }

    if info.get("supervision_hold"):
        # A DELIBERATE stop is not an outage. Report HELD — a third state, not
        # folded into OK (the monitor is NOT draining) nor DEGRADED (nothing is
        # wrong; a red here trains readers to skip the row).
        since_path.unlink(missing_ok=True)
        caps["drain_status"] = "HELD"
        caps["degraded_cause"] = "deliberately_stopped"
        rc = _register_capabilities(self_name, args.gateway, args.token_file, caps)
        print(f"heartbeat-check {self_name}: HELD (deliberate stop — "
              f"{_SUPERVISION_HOLD} present; `monitor start` clears it)")
        return rc

    if not stale:
        since_path.unlink(missing_ok=True)
        caps["drain_status"] = "OK"
        caps["drain_heartbeat_age_s"] = round(age, 1)
        rc = _register_capabilities(self_name, args.gateway, args.token_file, caps)
        print(f"heartbeat-check {self_name}: OK age={age:.0f}s "
              f"(threshold {stale_after_s}s, {threshold_src})")
        return rc

    interval_s = int(info.get("poll_s") or _DEFAULT_POLL_S_FALLBACK)
    started_at = (info.get("started_at") or 0)
    try:
        cause = _classify_drain_failure(
            self_name, info["pidfile_status"], hb=hb, live_pid=info.get("pid"),
            writer_uptime_s=(now - started_at) if started_at else None,
            interval_s=interval_s, emits_heartbeat=info.get("emits_heartbeat"))
    except subprocess.TimeoutExpired:
        cause = "unknown"
    try:
        since = float(json.loads(since_path.read_text(encoding="utf-8"))["since"])
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        since = now
        mesh._write_cursor_atomic(since_path, {"since": since})

    caps["drain_status"] = "DEGRADED"
    caps["degraded_cause"] = cause
    caps["degraded_since"] = since
    caps["drain_heartbeat_age_s"] = round(age, 1) if age is not None else None
    rc = _register_capabilities(self_name, args.gateway, args.token_file, caps)
    age_desc = f"{age:.0f}s" if age is not None else "never observed"
    print(f"heartbeat-check {self_name}: DEGRADED cause={cause} "
          f"age={age_desc} (threshold {stale_after_s}s, {threshold_src})",
          file=sys.stderr)
    return 1 if rc == 0 else rc


# ── install-task (#644 Windows supervision) ──────────────────────────────────

def _cmd_install_task(args: argparse.Namespace) -> int:
    """Register the runner+watchdog Task Scheduler pair for this peer.

    The mechanics live in a packaged .ps1 (ff53570's precedent: the waker
    installer) because ScheduledTasks cmdlets are the only sane registration
    surface; this verb is the discoverable, testable front door.
    """
    from importlib import resources

    script = resources.files("swarph_cli").joinpath(
        "scripts", "install_monitor_task_windows.ps1")
    if args.print_path:
        print(script)
        return 0
    if os.name != "nt":
        print(
            "swarph monitor install-task: Windows-only. On Linux the systemd "
            "units are the supervision layer (#517); this verb is the Windows "
            "equivalent (#644).",
            file=sys.stderr,
        )
        return 2

    self_name, state_dir = _resolve(args)
    # Parse sinks NOW so a bad --deliver fails before anything is registered.
    sinks = [mesh.parse_sink(spec) for spec in (args.deliver or ["pull"])]

    cmd = [
        "powershell.exe", "-NoLogo", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-File", str(script),
        "-Peer", self_name,
        "-StateDir", str(state_dir),
        "-Gateway", args.gateway,
        "-WatchdogIntervalMinutes", str(args.watchdog_min),
    ]
    for sink in sinks:
        cmd += ["-Deliver", sink.name]
    if args.swarph_bin:
        cmd += ["-SwarphBin", args.swarph_bin]
    if args.start:
        cmd.append("-Start")
    return proc_limit.call(subprocess.run, cmd, timeout=proc_limit.COMMAND_S, role="command", site="monitor.1564").returncode


# ── install-unit (#648 Linux supervision, #1686 macOS) ─────────────────────

_UNIT_TEMPLATE = ("systemd", "swarph-monitor@.service")
_UNIT_OUT = "swarph-monitor@.service"
_PLIST_TEMPLATE = ("launchd", "swarph-monitor.plist")
_PLIST_LABEL = "tech.brainsurfing.swarph.monitor"


def _install_platform() -> str:
    """Platform seam for install-unit: tests pin this to force a branch."""
    return sys.platform


def _read_packaged(rel: tuple) -> str:
    """A packaged resource, read from the INSTALLED package.

    A missing entry is a mis-built wheel, and it must say so by name: the
    clean-room can-fail for #648 rebuilds the wheel without the package-data
    entry and requires THIS error — not a FileNotFoundError traceback, which
    reads as a bug in the verb rather than the packaging it diagnoses.
    """
    from importlib import resources

    name = "/".join(rel)
    try:
        return resources.files("swarph_cli").joinpath(*rel).read_text(
            encoding="utf-8")
    except FileNotFoundError:
        raise RuntimeError(
            f"packaged resource '{name}' is ABSENT from this install — the "
            f"wheel is mis-built (#648: the package-data declaration is what "
            f"puts it there, and only a clean-room install sees the omission; "
            f"the source tree has the file either way). Reinstall from a "
            f"fixed wheel."
        ) from None


def _read_unit_template() -> str:
    return _read_packaged(_UNIT_TEMPLATE)


def _render_unit(template: str, *, gateway: str, user: str, home: str,
                 swarph_bin: str) -> str:
    """Substitute the install-time placeholders. %i (the peer) is systemd's to
    resolve per instance and must survive untouched; any <PLACEHOLDER> left
    standing means a substitution was missed, and a unit carrying one must not
    be written — the CLI would refuse the non-absolute value at poll time,
    which is loud but one layer too late."""
    out = (template
           .replace("<USER>", user)
           .replace("<HOME>", home)
           .replace("<GATEWAY>", gateway)
           .replace("<SWARPH_BIN>", swarph_bin))
    left = sorted(set(re.findall(r"<[A-Z_]+>", out)))
    if left:
        raise RuntimeError(
            f"unit template still carries unsubstituted placeholder(s) "
            f"{', '.join(left)} — refusing to emit a unit that would fail "
            f"after installation"
        )
    return out


def _render_plist(template: str, *, peer: str, gateway: str, home: str,
                  swarph_bin: str, log_dir: str) -> str:
    """Substitute the launchd placeholders. Any __PLACEHOLDER__ left standing
    means a substitution was missed, and a plist carrying one must not be
    written - launchd would run it verbatim and fail obscurely. Values go
    through the launchd renderer's XML escape first: a home with an
    ampersand or a gateway URL with a query string must still parse."""
    from swarph_cli.launchd_render import _xml_escape

    out = (template
           .replace("__PEER__", _xml_escape(peer))
           .replace("__SWARPH_BIN__", _xml_escape(swarph_bin))
           .replace("__HOME__", _xml_escape(home))
           .replace("__GATEWAY__", _xml_escape(gateway))
           .replace("__LOG_DIR__", _xml_escape(log_dir)))
    left = sorted(set(re.findall(r"__[A-Z_]+__", out)))
    if left:
        raise RuntimeError(
            f"plist template still carries unsubstituted placeholder(s) "
            f"{', '.join(left)} - refusing to emit a plist that would fail "
            f"after installation"
        )
    return out


def _cmd_install_unit_darwin(args: argparse.Namespace, gateway: str) -> int:
    """macOS (#1686): render the packaged launchd agent for one peer.

    Distribution only, like the systemd path: this renders and optionally
    writes the plist. Loading it (launchctl bootstrap) is the operator's
    act, not this verb's.
    """
    peer = getattr(args, "self_name", None)
    if not peer:
        print("swarph monitor install-unit: --as <peer> is required on macOS "
              "- the peer names the launchd Label and the agent file.",
              file=sys.stderr)
        return 2
    # The name reaches a file name, a directory and the plist, so it is
    # validated against the shared peer-name rule BEFORE anything is
    # built from it - a traversal or markup name must create nothing.
    from swarph_shared.cell import PEER_NAME_RE

    if not PEER_NAME_RE.fullmatch(peer):
        print(f"swarph monitor install-unit: --as {peer!r} is not a valid "
              f"peer name (must match {PEER_NAME_RE.pattern})",
              file=sys.stderr)
        return 2
    home = args.home or str(Path.home())
    swarph_bin = args.swarph_bin or f"{home}/.local/bin/swarph"
    log_dir = f"{home}/Library/Logs/swarph-monitor-{peer}"
    rendered = _render_plist(
        _read_packaged(_PLIST_TEMPLATE),
        peer=peer, gateway=gateway, home=home,
        swarph_bin=swarph_bin, log_dir=log_dir)

    if not args.write:
        print(rendered, end="")
        return 0

    if args.dir and args.dir != "/etc/systemd/system":
        target_dir = Path(args.dir)
    else:
        target_dir = Path(home) / "Library" / "LaunchAgents"
    target_dir.mkdir(parents=True, exist_ok=True)
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{_PLIST_LABEL}.{peer}.plist"
    target.write_text(rendered, encoding="utf-8")
    print(f"wrote {target}")
    uid = os.getuid() if hasattr(os, "getuid") else 501
    print(f"next: launchctl bootstrap gui/{uid} {target}")
    return 0


def _cmd_install_unit(args: argparse.Namespace) -> int:
    """Print or install the packaged swarph-monitor@.service template.

    Distribution only (#648): this verb renders and optionally writes the
    template. It does NOT enable or start an instance — that act starts a
    monitor, and it is the operator's, one cell at a time (#130's migration
    is commander-gated precisely because a broadcast is what created the
    original write race).
    """
    from importlib import resources

    if args.print_path:
        template = _PLIST_TEMPLATE if _install_platform() == "darwin" \
            else _UNIT_TEMPLATE
        print(resources.files("swarph_cli").joinpath(*template))
        return 0

    gateway = (args.gateway or "").strip()
    if not gateway:
        raise RuntimeError(
            "no gateway: pass --gateway or set MESH_GATEWAY_URL. A unit "
            "without one refuses on every poll — #578 removed the code "
            "default, so the env var IS the configuration and absent means "
            "absent."
        )
    if not gateway.startswith(("http://", "https://")):
        raise RuntimeError(
            f"gateway {gateway!r} is not an absolute http(s) URL — the "
            f"monitor would refuse it by name on every poll; fix it HERE, "
            f"where the refusal is free"
        )
    if _install_platform() == "darwin":
        return _cmd_install_unit_darwin(args, gateway)

    user = args.user or getpass.getuser()
    home = args.home or str(Path.home())
    swarph_bin = args.swarph_bin or f"{home}/.local/bin/swarph"

    rendered = _render_unit(_read_unit_template(), gateway=gateway,
                            user=user, home=home, swarph_bin=swarph_bin)

    if not args.write:
        print(rendered, end="")
        return 0

    if os.name == "nt":
        print("swarph monitor install-unit --write: Linux-only. On Windows "
              "the supervisor is `swarph monitor install-task` (#644).",
              file=sys.stderr)
        return 2
    target_dir = Path(args.dir)
    target = target_dir / _UNIT_OUT
    if not target_dir.is_dir() or not os.access(target_dir, os.W_OK):
        print(f"swarph monitor install-unit: {target_dir} is not writable — "
              f"rerun with sudo, or stage with --dir and install by hand.",
              file=sys.stderr)
        return 2
    target.write_text(rendered, encoding="utf-8")
    print(f"wrote {target}")
    peer = getattr(args, "self_name", None) or "<peer>"
    print(f"next: systemctl enable --now swarph-monitor@{peer}")
    return 0


# ── reexec-on-change + holds + install-reexec (#654) ────────────────────────

_REEXEC_TEMPLATES = {
    "swarph-monitor-reexec.path": ("systemd", "swarph-monitor-reexec.path"),
    "swarph-monitor-reexec.service": ("systemd", "swarph-monitor-reexec.service"),
}


def _read_reexec_hold(state_dir: Path) -> "dict | None":
    """The recorded reexec hold, or None. A CORRUPT hold reads as HELD with the
    parse failure as its reason — a hold that cannot be read must not render
    as no hold (absent-renders-as-good is the defect class this card kills)."""
    path = state_dir / _REEXEC_HOLD
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"reason": f"UNREADABLE HOLD FILE ({exc.__class__.__name__}) — "
                          f"treating as held; fix or remove {path}",
                "recorded_by": "?", "recorded_at": "?"}


def _fmt_reexec_hold(hold: dict) -> str:
    return (f"reexec HOLD: {hold.get('reason', '(no reason recorded)')} "
            f"(recorded by {hold.get('recorded_by', '?')} at "
            f"{hold.get('recorded_at', '?')})")


def _proc_start_iso(pid: int) -> "str | None":
    """The process's start time, from /proc — a running build is UNKNOWABLE
    from outside (#649: the process reports the disk's version), so the honest
    old-side coordinate is when this process STARTED. None where unreadable."""
    try:
        btime = next(int(line.split()[1]) for line in
                     Path("/proc/stat").read_text().splitlines()
                     if line.startswith("btime "))
        stat = Path(f"/proc/{pid}/stat").read_text()
        # field 22 (starttime, jiffies since boot); comm in parens may hold
        # spaces, so split after the LAST ')'
        after = stat[stat.rindex(")") + 2:].split()
        start_jiffies = int(after[19])
        hz = os.sysconf("SC_CLK_TCK")
        import datetime as _dt
        return _dt.datetime.fromtimestamp(
            btime + start_jiffies / hz, tz=_dt.timezone.utc).isoformat()
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _installed_build() -> "tuple[str, str, str]":
    """(version, package __init__ path, its mtime ISO) — read from the DISK,
    i.e. the build a restarted process will run."""
    import datetime as _dt
    from importlib import metadata, util
    version = metadata.version("swarph-cli")
    origin = util.find_spec("swarph_cli").origin
    mtime = _dt.datetime.fromtimestamp(
        Path(origin).stat().st_mtime, tz=_dt.timezone.utc).isoformat()
    return version, origin, mtime


def _systemctl_run(unit_args: list[str]) -> "int | None":
    """Seam for tests. None means the restart did not answer.

    The reexec loop still counts that tick as not done, and still restarts
    the next monitor. The sentence is printed there.
    """
    verb = unit_args[0] if unit_args else ""
    seconds = proc_limit.SYSTEMCTL_RESTART_S if verb == "restart" else proc_limit.LOOP_S
    try:
        return proc_limit.call(
            subprocess.run, ["systemctl", *unit_args],
            timeout=seconds, role="loop", site="monitor.1832",
        ).returncode
    except subprocess.TimeoutExpired:
        return None


def _sleep(seconds: float) -> None:
    """Seam for tests."""
    time.sleep(seconds)


def _peer_from_monitor_unit(unit: str) -> "str | None":
    """Mesh peer for a running ``swarph-monitor*.service`` unit.

    Template instances encode the peer in the unit name; bespoke units carry
    it in ``ExecStart --as`` (#665).
    """
    if unit.startswith("swarph-monitor@") and unit.endswith(".service"):
        return unit[len("swarph-monitor@"):-len(".service")]
    try:
        proc = proc_limit.call(subprocess.run, 
            ["systemctl", "show", unit, "-p", "ExecStart", "--value"],
            capture_output=True, text=True, check=True,
            encoding="utf-8", errors="replace", timeout=10,
         role="loop", site="monitor.1849")
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    text = proc.stdout.strip()
    if "monitor start" not in text:
        return None
    m = re.search(r"--as\s+(\S+)", text)
    return m.group(1) if m else None


def _supervised_monitor_units() -> "list[tuple[str, str]]":
    """Every running swarph-monitor unit → ``(peer, unit.service)``.

    Lists ``swarph-monitor*`` from systemd — template AND bespoke names — and
    confirms each unit's ExecStart is ``monitor start``. The old
    ``swarph-monitor@*`` glob alone missed bespoke-named units (#665).
    """
    try:
        out = proc_limit.call(subprocess.run, 
            ["systemctl", "list-units", "swarph-monitor*", "--state=running",
             "--no-legend", "--no-pager", "--plain"],
            capture_output=True, text=True, check=True,
            encoding="utf-8", errors="replace", timeout=proc_limit.LOOP_S, role="loop", site="monitor.1871").stdout
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "systemctl list-units did not answer in time (unknown)"
        ) from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        # Say WHY when the why is the platform: on Windows/macOS there is no
        # systemd, so "cannot list" is the expected abstention, not a fault. On
        # Linux a failing systemctl is a real fault and keeps the plain message.
        why = ("" if sys.platform.startswith("linux") else
               f": systemd supervision is Linux-only and this is {sys.platform}")
        raise RuntimeError(
            "systemctl cannot list running swarph-monitor instances" + why
        ) from exc
    by_peer: dict[str, str] = {}
    for line in out.splitlines():
        unit = line.split()[0] if line.split() else ""
        if not unit.endswith(".service"):
            continue
        if unit == "swarph-monitor-reexec.service":
            continue
        if not unit.startswith("swarph-monitor"):
            continue
        peer = _peer_from_monitor_unit(unit)
        if peer:
            by_peer[peer] = unit
    return sorted(by_peer.items(), key=lambda t: t[0])


def _unit_owned_instances() -> "list[str]":
    """Peer names whose monitor is running under a systemd unit RIGHT NOW."""
    return [peer for peer, _ in _supervised_monitor_units()]


def _count_pidfile_state_dirs(state_root: Path) -> int:
    """State dirs that have ever claimed a monitor pidfile (#665 denominator)."""
    if not state_root.is_dir():
        return 0
    n = 0
    for peer_dir in state_root.iterdir():
        if peer_dir.is_dir() and (peer_dir / "mesh-sidecar" / mesh._MONITOR_PIDFILE).exists():
            n += 1
    return n


def _is_swarph_monitor_unit_name(unit_leaf: str) -> bool:
    """True when a cgroup-derived unit leaf names a swarph monitor service."""
    return unit_leaf.startswith("swarph-monitor") and unit_leaf.endswith(".service")


def _cmd_reexec_on_change(args: argparse.Namespace) -> int:
    """Restart every UNIT-OWNED swarph-monitor@<peer> instance — staggered,
    hold-honouring, reported. Fired by swarph-monitor-reexec.path after a
    reinstall; runnable by hand (--apply) with a dry-run default.

    Scope is DECLARED (R6): a monitor this verb cannot restart (not owned by
    a systemd unit — tmux-scoped or hand-started) is NAMED in the report, so
    the box can never read fully covered while a fifth of it is untouched.
    """
    state_root = Path(args.state_root or "~/swarph_state").expanduser()
    version, origin, mtime = _installed_build()
    print(f"reexec-on-change: installed swarph-cli {version} "
          f"(package {origin}, mtime {mtime})")
    print("  note: a RUNNING process's build is unknowable from outside "
          "(#649) — 'running since' is the honest old-side coordinate")

    supervised = _supervised_monitor_units()
    supervised_peers = {peer for peer, _ in supervised}
    pidfile_dirs = _count_pidfile_state_dirs(state_root)
    held, out_of_scope, not_running, failed = [], [], [], []
    plan = []  # (peer, unit.service, since-string)
    for peer, unit in supervised:
        state_dir = state_root / peer / "mesh-sidecar"
        hold = _read_reexec_hold(state_dir)
        if hold:
            held.append(f"{peer} ({unit}) — {_fmt_reexec_hold(hold)}")
            continue
        pstatus, rec = mesh.pidfile_status(state_dir / mesh._MONITOR_PIDFILE)
        since = (_proc_start_iso(rec["pid"]) if pstatus == "live_ours"
                 else None) or f"unknown (pidfile {pstatus})"
        plan.append((peer, unit, since))

    # R6: monitors with a LIVE pidfile that no unit owns — tmux-scoped or
    # hand-started — are named, never omitted.
    if state_root.is_dir():
        for peer_dir in sorted(state_root.iterdir()):
            peer = peer_dir.name
            if peer in supervised_peers or not peer_dir.is_dir():
                continue
            state_dir = peer_dir / "mesh-sidecar"
            pstatus, rec = mesh.pidfile_status(state_dir / mesh._MONITOR_PIDFILE)
            if pstatus == "live_ours":
                derived = _derive_systemd_unit(rec["pid"])
                cgroup = _read_cgroup(rec["pid"]) or ""
                scope = next((p for p in reversed(cgroup.replace("\n", " ").split("/"))
                              if p), "unreadable cgroup")
                if derived and _is_swarph_monitor_unit_name(f"{derived}.service"):
                    # Enumerator missed a unit-owned monitor — name it loudly.
                    out_of_scope.append(
                        f"{peer} (pid {rec['pid']} in {derived}.service — "
                        f"unit-owned but not enumerated; fix the enumerator)"
                    )
                else:
                    out_of_scope.append(f"{peer} (pid {rec['pid']} in {scope})")
            elif pstatus in ("stale", "foreign"):
                not_running.append(f"{peer} (pidfile {pstatus} — revival is "
                                   f"the watchdog's job, not this verb's)")

    restarted_n = 0
    for i, (peer, unit, since) in enumerate(plan):
        if not args.apply:
            print(f"  would restart: {peer} via {unit} (running since {since})")
            continue
        rc = _systemctl_run(["restart", unit])
        if rc == 0:
            restarted_n += 1
            print(f"  reexec: {peer} restarted onto {version} via {unit} "
                  f"(was running since {since})")
        elif rc is None:
            failed.append(f"{peer} ({unit}, systemctl restart: no answer yet)")
            print(f"  reexec: {peer} ({unit}): no answer yet, the restart may still finish")
        else:
            failed.append(f"{peer} ({unit}, systemctl restart rc={rc})")
            print(f"  reexec FAILED: {peer} ({unit}, systemctl rc={rc})")
        if i < len(plan) - 1:
            _sleep(args.stagger_s)  # R3: serial, never simultaneous

    for line in held:
        print(f"  HELD, skipped: {line}")
    for line in not_running:
        print(f"  not running: {line}")
    # R6: the report is where out-of-scope cells exist at all.
    for line in out_of_scope:
        print(f"  OUT OF SCOPE (not unit-owned; cannot be re-exec'd here): {line}")
    action = "restarted" if args.apply else "would restart"
    print(f"reexec-on-change: {restarted_n if args.apply else len(plan)} {action}"
          f"{'' if args.apply else ' (DRY RUN — pass --apply to act)'}, "
          f"{len(supervised)} unit-supervised, {pidfile_dirs} state dirs with pidfile, "
          f"{len(held)} held, {len(out_of_scope)} out of scope, "
          f"{len(not_running)} not running, {len(failed)} failed")
    return 1 if failed else 0


def _cmd_hold_reexec(args: argparse.Namespace) -> int:
    reason = (args.reason or "").strip()
    if not reason:
        print("swarph monitor hold-reexec: --reason is required — a hold "
              "without its reason is a note nobody can act on later",
              file=sys.stderr)
        return 2
    self_name, state_dir = _resolve(args)
    import datetime as _dt
    hold = {"reason": reason, "recorded_by": self_name,
            "recorded_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}
    (state_dir / _REEXEC_HOLD).write_text(json.dumps(hold, indent=2),
                                          encoding="utf-8")
    print(f"reexec hold recorded for {self_name}: {reason}")
    print("  the reinstall path unit will SKIP this monitor; "
          "`swarph monitor clear-reexec-hold` lifts it")
    return 0


def _cmd_clear_reexec_hold(args: argparse.Namespace) -> int:
    self_name, state_dir = _resolve(args)
    path = state_dir / _REEXEC_HOLD
    if not path.exists():
        print(f"no reexec hold recorded for {self_name}")
        return 0
    hold = _read_reexec_hold(state_dir)
    path.unlink()
    print(f"reexec hold cleared for {self_name} "
          f"(was: {hold.get('reason', '?')})")
    return 0


def _resolve_consumed_tree(swarph_bin: str, pythonpath: str = None) -> tuple:
    """#807: (interpreter, init_path, how) for the tree the swarph BINARY loads.
    Reads the shim's shebang, asks that interpreter where swarph_cli lives. The
    installer's own interpreter is the wrong witness (a pipx-run installer watched
    the pipx tree while the monitors loaded the pip --user tree). Returns
    (interpreter, None, why) when the shim or its interpreter cannot answer."""
    import subprocess
    try:
        first = Path(swarph_bin).read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError) as e:
        return None, None, f"shim {swarph_bin} unreadable ({type(e).__name__})"
    if not first.startswith("#!"):
        return None, None, f"shim {swarph_bin} has no shebang"
    parts = first[2:].strip().split()
    interp = parts[-1] if parts and parts[0].endswith("/env") else parts[0]
    # The child must see what the MONITORS see: no PYTHONPATH / PYTHONHOME from
    # whoever runs the installer (a dev shell's PYTHONPATH=src would otherwise be
    # reported as "the tree the monitors load" — the exact misreading this fixes).
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSAFEPATH")}
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    try:
        r = proc_limit.call(subprocess.run, [interp, "-c", "import swarph_cli, sys; print(swarph_cli.__file__)"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=20, env=env, role="loop", site="monitor.2065")
    except (OSError, subprocess.SubprocessError) as e:
        return interp, None, f"{interp} could not be asked ({type(e).__name__})"
    if r.returncode != 0 or not r.stdout.strip():
        return interp, None, f"{interp} cannot import swarph_cli (rc={r.returncode})"
    return interp, r.stdout.strip().replace("\\", "/"), f"resolved from {swarph_bin} -> {interp}"


_USER_SITE_RE = re.compile(r"^(.*/\.local/lib/python[0-9]+\.[0-9]+/site-packages)/swarph_cli/__init__\.py$")


def _user_site_of(init_path: str):
    """The user-site dir a swarph_cli __init__ lives in, or None (pipx venv, system)."""
    m = _USER_SITE_RE.match((init_path or "").replace("\\", "/"))
    return m.group(1) if m else None


def _owner_user_site(swarph_bin: str, interp: str):
    """#807 (root cannot see the user site): the pip --user tree of the SHIM'S OWNER for
    the shim's interpreter — ~owner/.local/lib/pythonX.Y/site-packages — if swarph_cli
    is there. The unit runs as root and root's interpreter never searches another
    user's site, so the installer must find it by construction, not by import."""
    import pwd, subprocess
    try:
        home = pwd.getpwuid(Path(swarph_bin).stat().st_uid).pw_dir
        r = proc_limit.call(subprocess.run, [interp, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=20, role="loop", site="monitor.2092")
    except (OSError, KeyError, subprocess.SubprocessError):
        return None
    ver = r.stdout.strip()
    if r.returncode != 0 or not re.fullmatch(r"[0-9]+\.[0-9]+", ver):
        return None
    cand = f"{home}/.local/lib/python{ver}/site-packages"
    return cand if Path(cand, "swarph_cli", "__init__.py").exists() else None


def _condition_probe(interpreter: str, pythonpath: str = None) -> tuple:
    """Run the unit's ExecCondition NOW, as the user running this verb, with the env the
    unit will have. (ok, detail). The 2026-09-15 lesson: a condition that fails on every
    fire is a SKIP (Result=success) — OnFailure never fires, and the unit is quieter than
    the failed state it replaced. So the writer checks it before it writes."""
    import subprocess
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSAFEPATH")}
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    try:
        r = proc_limit.call(subprocess.run, [interpreter, "-c", "import swarph_cli"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20, env=env, role="loop", site="monitor.2114")
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{interpreter} could not be run ({type(e).__name__})"
    if r.returncode == 0:
        return True, "OK"
    last = (r.stderr.strip().splitlines() or ["(no stderr)"])[-1]
    return False, f"rc={r.returncode}: {last}"


def _proc_pythonpath(pid: int):
    """PYTHONPATH of a running process (from /proc/<pid>/environ), or None."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    for item in raw.split(b"\0"):
        if item.startswith(b"PYTHONPATH="):
            return item[len(b"PYTHONPATH="):].decode("utf-8", "replace") or None
    return None


def _resident_trees(state_root: Path) -> dict:
    """#807 (third defect, droplet 2026-09-15): the trees the RESIDENTS load, read from
    each supervised monitor's OWN process — /proc/<pid>/exe is its interpreter, and that
    interpreter, with the process's own PYTHONPATH, reports swarph_cli.__file__.
    Neither the shim nor the installer's interpreter can be the reference: droplet's
    residents ran the system tree while the shim was pipx. Returns
    {init_path: {"cells": [...], "interpreter": ...}} plus an "_unreadable" list of
    (peer, why) for residents whose process this user cannot inspect."""
    import subprocess
    out, unreadable = {}, []
    for peer, unit in _supervised_monitor_units():
        pstatus, rec = mesh.pidfile_status(state_root / peer / "mesh-sidecar" / mesh._MONITOR_PIDFILE)
        if not str(pstatus).startswith("live") or not rec or not rec.get("pid"):
            continue
        pid = int(rec["pid"])
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError as e:
            unreadable.append((peer, f"pid {pid}: /proc/{pid}/exe unreadable ({type(e).__name__}) — run as root to read it"))
            continue
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSAFEPATH")}
        pp = _proc_pythonpath(pid)
        if pp:
            env["PYTHONPATH"] = pp
        try:
            r = proc_limit.call(subprocess.run, [exe, "-c", "import swarph_cli; print(swarph_cli.__file__)"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=20, env=env, role="loop", site="monitor.2161")
        except (OSError, subprocess.SubprocessError) as e:
            unreadable.append((peer, f"pid {pid}: {exe} could not be asked ({type(e).__name__})"))
            continue
        if r.returncode != 0 or not r.stdout.strip():
            unreadable.append((peer, f"pid {pid}: {exe} cannot import swarph_cli (rc={r.returncode})"))
            continue
        init = r.stdout.strip().replace("\\", "/")
        out.setdefault(init, {"cells": [], "interpreter": exe})["cells"].append(peer)
    out["_unreadable"] = unreadable
    return out


def _cmd_install_reexec(args: argparse.Namespace) -> int:
    """Print or install the reexec .path/.service pair.

    R2: the watched path is resolved FROM THE LIVE INTERPRETER at install
    time (importlib, not a literal) — a hardcoded site-packages path is
    correct at merge and silently wrong at the next interpreter bump. The
    same bump caveat applies to the INSTALLED unit: after a pipx interpreter
    change, re-run this verb.
    """
    from importlib import util

    if args.print_path:
        from importlib import resources
        for name, rel in _REEXEC_TEMPLATES.items():
            print(resources.files("swarph_cli").joinpath(*rel))
        return 0

    home = str(Path.home())
    swarph_bin = args.swarph_bin or f"{home}/.local/bin/swarph"
    state_root = args.state_root or f"{home}/swarph_state"
    # #807: the watched tree is the one the MONITORS load — ask the shim's own
    # interpreter, not the interpreter running this verb.
    interpreter, init_path, how = _resolve_consumed_tree(swarph_bin)
    residents = _resident_trees(Path(state_root))
    unreadable = residents.pop("_unreadable", [])
    pythonpath = None
    if init_path is None and interpreter:
        # #807 (2026-09-15): run as root, the shim's interpreter cannot import a pip
        # --user install at all — the same ModuleNotFoundError as a mid-install
        # window, on EVERY fire. Find the owner's user site by construction.
        us = _owner_user_site(swarph_bin, interpreter)
        if us:
            _i, init2, how2 = _resolve_consumed_tree(swarph_bin, pythonpath=us)
            if init2:
                init_path, how = init2, (f"{how2} via the shim owner's user site — {interpreter} "
                                         f"alone cannot import it (this user is not the owner, e.g. root)")
    if init_path is None:
        if not residents:
            raise RuntimeError("cannot resolve the installed swarph_cli package path from the "
                               f"shim ({how}) and no resident's process could be read — is this "
                               "a broken install?")
        # the tree most residents load is the best-attested one
        init_path = max(residents, key=lambda t: len(residents[t]["cells"]))
        interpreter = interpreter or residents[init_path]["interpreter"]
        how = f"{how}; taken from the residents' processes instead"
    # The WATCHED set is what the residents load (one line per distinct tree), plus
    # the shim's tree because the ExecStart runs the shim. Never the installer's own
    # import: that was the third #807 defect (droplet — shim pipx, residents system).
    watched = {init_path: {"cells": [], "shim": True}}
    for t, info in residents.items():
        watched.setdefault(t, {"cells": [], "shim": False})["cells"].extend(info["cells"])
    extra_trees = [t for t in watched if t != init_path]

    def _label(t):
        cells = sorted(watched[t]["cells"])
        who = f"loaded by: {', '.join(cells)}" if cells else "NO resident loads it"
        return (f"{who}; the shim's tree (ExecStart runs it)" if watched[t]["shim"] else who)
    # A user-site tree is invisible to root's interpreter: the unit runs as root, so
    # the site the monitors load is handed to it explicitly. A pipx/venv tree needs
    # nothing (its interpreter owns its site) and gets no Environment= line.
    pythonpath = _user_site_of(init_path)
    env_line = f"Environment=PYTHONPATH={pythonpath}\n" if pythonpath else ""
    # Provenance (2026-09-15): a unit on disk could not say what produced it, so a
    # render from an unreleased checkout was indistinguishable from a release.
    # The PACKAGE PATH is the field that tells a release apart from a checkout: an
    # unreleased tree reports the last release's __version__ until the bump, and
    # the interpreter is the same either way (lab-ovh, #420 review, measured).
    import swarph_cli as _pkg
    from swarph_cli import __version__ as _ver
    from datetime import datetime, timezone
    rendered_by = (f"swarph-cli {_ver} ({str(_pkg.__file__).replace(chr(92), '/')}) "
                   f"install-reexec, {sys.executable}, "
                   f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    rendered = {}
    for name, rel in _REEXEC_TEMPLATES.items():
        text = _read_packaged(rel)
        out = (text
               .replace("<SITE_PACKAGES_INIT>", init_path)
               .replace("<INTERPRETER>", interpreter or sys.executable)
               .replace("<SWARPH_BIN>", swarph_bin)
               .replace("<STATE_ROOT>", state_root)
               .replace("<ENV_PYTHONPATH>\n", env_line)
               .replace("<RENDERED_BY>", rendered_by))
        if name.endswith(".path") and extra_trees:
            out = out.replace(f"PathChanged={init_path}\n",
                              f"PathChanged={init_path}\n"
                              + "".join(f"PathChanged={t}\n" for t in extra_trees))
        left = sorted(set(re.findall(r"<[A-Z_]+>", out)))
        if left:
            raise RuntimeError(
                f"template {name} still carries unsubstituted placeholder(s) "
                f"{', '.join(left)} — refusing to emit it")
        rendered[name] = out

    dropins = {}
    if args.on_failure:
        for name in _REEXEC_TEMPLATES:
            dropins[f"{name}.d/10-onfailure.conf"] = (
                f"# #807: written by `swarph monitor install-reexec --on-failure`; box-local.\n"
                f"[Unit]\nOnFailure={args.on_failure}\n")
    import getpass
    cond_ok, cond_detail = _condition_probe(interpreter or sys.executable, pythonpath)
    who = getpass.getuser()
    if not args.write:
        for name, text in rendered.items():
            print(f"# ── {name} ──")
            print(text, end="")
        for name, text in dropins.items():
            print(f"# ── {name} ──")
            print(text, end="")
        print(f"# watching: {init_path} ({how}) — {_label(init_path)}")
        print(f"# condition check as {who}: {'OK' if cond_ok else 'FAILS — ' + cond_detail}"
              + ("" if cond_ok else " (the unit would be SKIPPED on every fire; --write will refuse)"))
        for t in extra_trees:
            print(f"# also watching: {t} — {_label(t)}")
        for peer, why in unreadable:
            print(f"# resident NOT inspected: {peer} — {why}")
        print(f"# import check: {interpreter or sys.executable} -c 'import swarph_cli'")
        print("# interpreter bump moves site-packages — re-run "
              "`swarph monitor install-reexec --write` after one")
        return 0

    if os.name == "nt":
        print("swarph monitor install-reexec --write: Linux-only.",
              file=sys.stderr)
        return 2
    if not cond_ok:
        print(f"swarph monitor install-reexec --write: REFUSED — the ExecCondition this unit would "
              f"carry fails right now for {who}: {interpreter or sys.executable} -c 'import swarph_cli' "
              f"→ {cond_detail}. Installed, it would be SKIPPED on every fire (Result=success, no "
              f"OnFailure) — a control quieter than the failed state it replaces. Nothing written.",
              file=sys.stderr)
        return 2
    target_dir = Path(args.dir)
    if not target_dir.is_dir() or not os.access(target_dir, os.W_OK):
        print(f"swarph monitor install-reexec: {target_dir} is not writable — "
              f"rerun with sudo, or stage with --dir and install by hand.",
              file=sys.stderr)
        return 2
    for name, text in rendered.items():
        (target_dir / name).write_text(text, encoding="utf-8")
        print(f"wrote {target_dir / name}")
    for name, text in dropins.items():
        (target_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (target_dir / name).write_text(text, encoding="utf-8")
        print(f"wrote {target_dir / name}")
    print(f"watching: {init_path} ({how}) — {_label(init_path)}")
    print(f"condition check as {who}: OK" + (f" (PYTHONPATH={pythonpath})" if pythonpath else ""))
    for t in extra_trees:
        print(f"also watching: {t} — {_label(t)}")
    for peer, why in unreadable:
        print(f"resident NOT inspected: {peer} — {why}")
    print("next: systemctl daemon-reload && systemctl reset-failed swarph-monitor-reexec.path "
          "swarph-monitor-reexec.service && systemctl enable --now swarph-monitor-reexec.path")
    print("next: systemctl enable --now swarph-monitor-reexec.path")
    print("NOTE: an interpreter bump moves site-packages — re-run this verb "
          "after one, or the watch goes silently dead (R2).")
    return 0


def run_monitor(argv: list[str]) -> int:
    # This cell-user path must not build any gateway/token monitor configuration.
    if argv[:1] == ["wake-from-inbox"]:
        from swarph_cli import cell_wake
        return cell_wake.main(argv[1:])
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "start":
            return _cmd_start(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "stop":
            return _cmd_stop(args)
        if args.command == "arm-check":
            return _cmd_arm_check(args)
        if args.command == "heartbeat-check":
            return _cmd_heartbeat_check(args)
        if args.command == "install-task":
            return _cmd_install_task(args)
        if args.command == "install-unit":
            return _cmd_install_unit(args)
        if args.command == "reexec-on-change":
            return _cmd_reexec_on_change(args)
        if args.command == "hold-reexec":
            return _cmd_hold_reexec(args)
        if args.command == "clear-reexec-hold":
            return _cmd_clear_reexec_hold(args)
        if args.command == "install-reexec":
            return _cmd_install_reexec(args)
        parser.error(f"unknown command: {args.command}")
    except mesh.MonitorSinkError as exc:
        print(f"swarph monitor: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"swarph monitor: {exc}", file=sys.stderr)
        return 2
    return 2
