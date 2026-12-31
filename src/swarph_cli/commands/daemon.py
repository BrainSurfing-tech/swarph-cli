"""``swarph daemon`` — Phase 5.6 foreground drain loop per PLAN.md §16.

The structural retirement of the orphaned-tail-F class. Replaces the
4-layer ``tail -F | grep | Monitor | systemd | cron poll`` stack with
one foreground process that polls the gateway directly and writes
the cursor transactionally (write-and-rename, no half-flushed state).

Liveness check collapses to::

    ps aux | grep '[s]warph daemon'

— zero output = monitoring is down.

Default mode is **surface-only** (DMs printed + logged, never auto-replied).
``--auto-act`` flips on the AI-to-AI default per CLAUDE.md DM SEMANTICS,
routing incoming DMs to handlers registered via ``@swarph.on_dm(...)``.
v0.5.0 ships the daemon + cursor + signals + backoff; handler registration
+ ``MeshClient.watch()`` event stream + REPL drain coroutine + capability
advert + heartbeat self-reporting land in v0.5.1+ per PLAN §16.4 / §16.4a /
§16.4b.

Loud-on-down discipline (PLAN §16.5): the daemon never silently exits.
SIGINT / SIGTERM trigger a clean drain + cursor flush + non-zero shell
liveness signal; uncaught exceptions land on stderr loudly. ``ps aux``
is the only thing that needs to be checked.

Open question §16.7 #2 resolution: ``--auto-act`` default OFF (lab read +
drop's standing-auth lane discretion). Daemon-launchers in §15.4 step 6
include ``--auto-act`` explicitly so AI peers opt in at provisioning time.

Open question §16.7 #3 resolution: cursor format stays single-row JSON
with write-and-rename atomic semantics. If flush fails mid-write the
rename never happens and the previous cursor stands — no append-only
log needed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Optional

from swarph_cli import identity
from swarph_cli import session_bridge, stall_alert
from swarph_cli.console_safe import print_safe
from swarph_cli.delivery_queue import DeliveryQueue
from swarph_cli.gateway_default import GatewayNotConfigured, env_gateway, require_gateway


_DEFAULT_POLL_S = 30
_BACKOFF_EMPTY_THRESHOLD = 5  # consecutive empty polls before backing off
_BACKOFF_EMPTY_SECONDS = 60
_BACKOFF_5XX_THRESHOLD_SECONDS = 300  # 5 min of consecutive 5xx
_BACKOFF_5XX_SECONDS = 300
_LOUD_DISCONNECT_SECONDS = 600  # emit loud line every minute past this


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="swarph daemon",
        description=(
            "Phase 5.6 mesh inbox drain daemon per PLAN.md §16. "
            "Foreground process; loud-on-down; transactional cursor."
        ),
    )
    p.add_argument(
        "--state-dir",
        default=None,
        help="state directory containing cursor.json + inbox.log "
        "(default: ~/swarph_state/<self>/).",
    )
    p.add_argument(
        "--self",
        dest="self_name",
        default=None,
        help="canonical name of this peer (default: $SWARPH_SELF or "
        "the directory name of --state-dir).",
    )
    p.add_argument(
        "--gateway",
        default=env_gateway(),
        help="mesh-gateway base URL.",
    )
    p.add_argument(
        "--token-file",
        default=None,
        help="optional secrets file path (mode 0600 expected).",
    )
    p.add_argument(
        "--poll-seconds",
        type=int,
        default=_DEFAULT_POLL_S,
        help=f"base poll cadence in seconds (default: {_DEFAULT_POLL_S}).",
    )
    p.add_argument(
        "--auto-act",
        action="store_true",
        help="deprecated compatibility flag. Direct terminal delivery is disabled; "
        "DMs remain in the receipt-gated DeliveryQueue for a service executor.",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="run a single poll iteration then exit (test mode).",
    )
    return p


def _resolve_self_name(arg: Optional[str], state_dir: Path) -> str:
    name, _ = identity.declared(arg, env=identity.SELF_ONLY)
    return name if name is not None else state_dir.name


def _resolve_state_dir(arg: Optional[str], self_name_arg: Optional[str]) -> Path:
    if arg:
        return Path(arg).expanduser()
    self_name = identity.declared(self_name_arg, env=identity.SELF_ONLY)[0]
    if self_name:
        return Path.home() / "swarph_state" / self_name
    # Last resort — a self_name is needed to disambiguate; surface error.
    raise SystemExit(
        "swarph daemon: cannot resolve state directory. "
        "Pass --state-dir <path> or set $SWARPH_SELF."
    )


def _resolve_token(token_file_arg: Optional[str]) -> str:
    """DELEGATES to onboard's resolver (#243) — and this docstring used to lie.

    It read "Mirror onboard's resolution. env -> secrets.toml mode 0600 ->
    prompt", which describes a COPY. The body has always been a delegation, so
    the fix for #243 reached this verb for free — but a reader auditing which
    verbs inherited the retired-credential bug would have read this line and
    concluded daemon had its own broken copy. I did exactly that, and carded it.

    >>> A DOCSTRING THAT DESCRIBES A COPY OVER A BODY THAT DELEGATES IS A STALE
    RECORD, AND IT COSTS THE NEXT READER THE SAME WRONG CONCLUSION. <<< The
    resolution order it names is also now wrong: onboard gained
    ~/.config/swarph/<SWARPH_SELF>.peer_token and REFUSES rather than prompting.
    Naming the delegation instead of restating the order means this cannot go
    stale again.
    """
    from swarph_cli.commands.onboard import _resolve_token as _onboard_resolve

    return _onboard_resolve(token_file_arg)


# ---------------------------------------------------------------------------
# Cursor — single-row JSON with write-and-rename atomic semantics
# ---------------------------------------------------------------------------


DAEMON_PIDFILE = "daemon.pid"


def _write_daemon_pidfile(state_dir: Path) -> Optional[Path]:
    """Announce that a daemon owns this state dir.

    `swarph monitor` shares this exact layout (cursor.json + inbox.log) and
    refuses to start when it finds this file live -- two writers on one cursor
    lose or repeat DMs, silently (droplet, PR #139 review). Best-effort: a
    daemon that cannot write its pidfile still runs, because refusing to start
    the daemon over a marker file would be a worse failure than the race it
    prevents. monitor's second detector (`tasks_snapshot` in cursor.json)
    covers that gap and every daemon predating this file.
    """
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        path = state_dir / DAEMON_PIDFILE
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError as exc:
        _print_safe(f"[swarph-daemon] could not write {DAEMON_PIDFILE}: {exc}",
              file=sys.stderr, flush=True)
        return None


def _read_cursor(path: Path) -> dict:
    if not path.exists():
        return {"last_msg_id": 0, "tasks_snapshot": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        # Loud — corrupted cursor needs operator attention, not silent reset.
        _print_safe(
            f"[swarph-daemon] CORRUPTED cursor at {path}: {exc}. "
            f"Refusing to overwrite. Inspect manually.",
            file=sys.stderr,
            flush=True,
        )
        raise


def _write_cursor_atomic(path: Path, cursor: dict) -> None:
    """Write-and-rename: write to a tmp file in the same dir, then atomic
    rename over the target. Failed mid-write leaves the previous cursor
    intact — open question §16.7 #3 resolution."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(cursor, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)  # atomic on POSIX + Windows ≥3.3


# ---------------------------------------------------------------------------
# HTTP — stdlib only, no httpx
# ---------------------------------------------------------------------------


def _http_get(url: str, *, token: str, timeout: float = 10.0) -> tuple[int, dict]:
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            body = {"detail": str(exc)}
        return exc.code, body
    except urllib.error.URLError as exc:
        # Network-level failure — gateway down, DNS, etc.
        return 0, {"detail": str(exc)}


# ---------------------------------------------------------------------------
# Daemon state + loop
# ---------------------------------------------------------------------------


class DaemonState:
    """Mutable state held by the drain loop. Surfaced as a class so tests
    can inspect post-run."""

    def __init__(self, *, self_name: str, state_dir: Path, gateway: str,
                 token: str, poll_s: int, auto_act: bool):
        self.self_name = self_name
        self.state_dir = state_dir
        self.gateway = gateway
        self.token = token
        self.poll_s = poll_s
        self.auto_act = auto_act
        self.cursor_path = state_dir / "cursor.json"
        self.inbox_log_path = state_dir / "inbox.log"
        self.queue = DeliveryQueue(state_dir / "delivery_queue.json")
        # The tmux/psmux session hosting the agent is usually named after the
        # cell, but a cell's mesh id can differ from its session name (verified
        # on lab-ovh: mesh self_name="lab-ovh" but the session is named "lab").
        # SWARPH_SESSION_NAME overrides the session used for pane resolution;
        # defaults to self_name.
        self.session_name = os.environ.get("SWARPH_SESSION_NAME", self_name)
        # #682: probe_pane is per-membrane. $SWARPH_PROVIDER is the explicit
        # stamp; a missing value fails closed (unknown → defer), never
        # defaults to Claude's markers.
        self.provider = os.environ.get("SWARPH_PROVIDER")
        self.cursor = _read_cursor(self.cursor_path)
        self.consecutive_empty = 0
        self.disconnect_since: Optional[float] = None
        self.iterations = 0
        self.dms_seen = 0
        self.shutdown_requested = False


def _log_dm(state: DaemonState, dm: dict) -> None:
    """Both stdout (visible to operator + journald) AND inbox.log (cursor
    audit trail). Inbox.log is append-only structured JSONL.

    >>> THE AUDIT WRITE COMES FIRST AND THE OPERATOR LINE CANNOT KILL THE LOOP. <<<
    MEASURED on workstation-lc 2026-07-29 (French Windows, cp1252 console, Task
    Scheduler): this function printed a hardcoded U+2192 to a charmap stdout, raising
    UnicodeEncodeError on EVERY DM. `_drain_iteration` aborted, THE CURSOR NEVER
    ADVANCED, ZERO DMS WERE DELIVERED — and the outer handler swallowed it as
    "iteration error (continuing)", so Get-ScheduledTask reported Running and every
    surface was green. THE CELL WAS DM-BLIND WITH NOTHING ANYWHERE SAYING SO.

    Three separate faults, fixed separately because each is sufficient alone:
      1. the separator was a hardcoded non-ASCII character -> now ASCII "->"
      2. DM CONTENT is arbitrary (French, emoji, arrows) and reprs unescaped on py3,
         so the console can still refuse it -> the write is encode-safe
      3. >>> A DISPLAY FAILURE MUST NEVER BE ABLE TO STOP DELIVERY. <<< The audit
         trail is written FIRST, and the operator line is best-effort. Losing a
         console line is cosmetic; losing the cursor is a silent outage.
    """
    # 1. AUDIT FIRST — utf-8 explicitly, never the locale default. If anything below
    #    fails, the DM is already durably recorded and the cursor may safely advance.
    state.inbox_log_path.parent.mkdir(parents=True, exist_ok=True)
    with state.inbox_log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(dm) + "\n")

    # 2. OPERATOR LINE — best-effort, ASCII separator, and encode-safe against a
    #    console that cannot represent the content.
    line = (
        f"[{dm.get('created_at', '?')}] "
        f"id={dm['id']} from={dm.get('from_node')} kind={dm.get('kind')} "
        f"-> {dm['content'][:120]!r}"
    )
    _print_safe(line)


# The guard now lives in swarph_cli.console_safe so the modules daemon IMPORTS
# (delivery_queue, stall_alert, session_bridge) can use it too — siting it here
# is what left them unguarded in the published 0.40.1. Alias kept: _print_safe is
# this module's established spelling and the AST coverage test keys on it.
_print_safe = print_safe


def _route_to_handler(state: DaemonState, dm: dict) -> None:
    """Record every drained DM in the authoritative owed-work ledger."""
    state.queue.enqueue(dm)


_MAX_CONTENT = 2000  # per-DM content cap in the injected block — bounds the
# send-keys argv so an oversized DM can't fail inject (ARG_MAX) and silently
# wedge the whole queue behind it.


def _render_delivery_block(entries: list) -> str:
    """The compact block injected into the session — the resident model reads
    it as 'you have N mesh DM(s), act per DM SEMANTICS'."""
    lines = [f"📨 mesh delivery ({len(entries)} new):"]
    for e in entries:
        c = e.get("content") or ""
        if len(c) > _MAX_CONTENT:
            c = c[:_MAX_CONTENT] + "…(truncated)"
        lines.append(
            f"  · from={e.get('from')} kind={e.get('kind')}: {c}"
        )
    lines.append("(act per DM SEMANTICS — reply AI-to-AI via mesh-gateway; "
                 "loop human only across a privilege boundary)")
    return " ".join(lines)


def _legacy_attempt_delivery_removed(state: DaemonState) -> None:
    """Retained temporarily for source archaeology; never call this function."""
    # The legacy implementation follows, but the unconditional return keeps
    # an accidental import from restoring pane injection during the migration.
    return
    """
    if not state.auto_act:
        return
    try:
        if not state.queue.pending():
            return
        # Wake-gate: only inject when an ACTIONABLE DM is queued. If only
        # ride-along entries (fyi/status/broadcast-answer) are pending, hold
        # them — they deliver in the batch when the next actionable DM wakes
        # the cell. This is what prevents fyi-churn on an idle cell. Not a
        # stall (no deferred bump) — an intentional wait.
        if not state.queue.any_wake():
            return
        pane = session_bridge.resolve_session_pane(state.session_name)
        if pane is None:
            # Headless / non-standard cell — stay surface-only; DMs remain
            # queued (already logged). Not an error.
            return
        st = session_bridge.probe_pane(pane, provider=state.provider)
        if st == "modal":
            if session_bridge.try_dismiss_safe_modal(pane) and \
                    session_bridge.probe_pane(pane, provider=state.provider) == "idle":
                st = "idle"
        if st not in ("idle",):
            n = state.queue.bump_deferred()
            if stall_alert.is_alert_tick(n):
                stall_alert.send_stall_alert(
                    state.gateway, state.token, state.self_name,
                    n, len(state.queue.pending()),
                )
            return
        entries = state.queue.pending()
        block = _render_delivery_block(entries)
        if session_bridge.inject(pane, block):
            stalled = state.queue.deferred_ticks
            state.queue.remove({e["id"] for e in entries})
            state.queue.reset_deferred()
            if stalled:
                stall_alert.clear_stall_alert(
                    state.gateway, state.token, state.self_name)
        # inject failure → leave queued, retry next tick (no counter bump —
        # the cell was idle; a send failure is transient, not a stall).
    except Exception as exc:  # noqa: BLE001 — bridge must never crash the loop
        _print_safe(f"[swarph-daemon] delivery error (continuing): "
              f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


    """


def attempt_delivery(state: DaemonState) -> None:
    """Fail closed until the card #378 service executor can receipt work.

    This compatibility shim intentionally does not resolve, probe, or inject
    into a human-owned pane. The DeliveryQueue remains the owed-work ledger.
    """
    return


def _select_next_poll_seconds(state: DaemonState) -> int:
    """Backoff per §16.2: empty-poll backoff after 5 consecutive empties,
    5xx backoff after 5 min of consecutive failures."""
    if state.disconnect_since is not None:
        if (time.time() - state.disconnect_since) > _BACKOFF_5XX_THRESHOLD_SECONDS:
            return _BACKOFF_5XX_SECONDS
    if state.consecutive_empty >= _BACKOFF_EMPTY_THRESHOLD:
        return _BACKOFF_EMPTY_SECONDS
    return state.poll_s


async def _drain_iteration(state: DaemonState) -> None:
    """One poll → handle → cursor-write cycle. Errors logged loud; never
    raises out of the loop."""
    state.iterations += 1
    last_id = state.cursor.get("last_msg_id", 0)
    # Note: gateway query param is `to=` (NOT `to_node=`). The latter is
    # silently ignored — bit the entire session's drain code which had
    # python-side filters masking the issue. Defense-in-depth: also
    # filter from_node != self_name client-side in case any future
    # gateway quirk re-introduces outbound bleed-through.
    url = (
        f"{state.gateway}/messages?to={state.self_name}"
        f"&limit=50"
    )
    status, body = _http_get(url, token=state.token)

    if status == 0:
        # Network-level failure
        if state.disconnect_since is None:
            state.disconnect_since = time.time()
        elapsed = time.time() - state.disconnect_since
        if elapsed > _LOUD_DISCONNECT_SECONDS:
            _print_safe(
                f"[swarph-daemon] LOUD: gateway unreachable for "
                f"{elapsed:.0f}s — {body.get('detail', '?')}",
                file=sys.stderr,
                flush=True,
            )
        return
    if status >= 500:
        if state.disconnect_since is None:
            state.disconnect_since = time.time()
        _print_safe(
            f"[swarph-daemon] gateway 5xx {status}: {body.get('detail', '?')}",
            file=sys.stderr,
            flush=True,
        )
        return
    if status >= 400:
        _print_safe(
            f"[swarph-daemon] gateway {status}: {body.get('detail', '?')}",
            file=sys.stderr,
            flush=True,
        )
        return

    # Success — clear disconnect tracking
    state.disconnect_since = None

    messages = [
        m
        for m in body.get("messages", [])
        if m["id"] > last_id and m.get("from_node") != state.self_name
    ]
    if not messages:
        state.consecutive_empty += 1
        return

    # Process oldest-first so cursor monotonically advances
    messages.sort(key=lambda m: m["id"])
    state.consecutive_empty = 0
    new_last_id = last_id
    for dm in messages:
        _log_dm(state, dm)
        _route_to_handler(state, dm)
        state.dms_seen += 1
        new_last_id = max(new_last_id, dm["id"])

    state.cursor["last_msg_id"] = new_last_id
    _write_cursor_atomic(state.cursor_path, state.cursor)


async def _drain_loop(state: DaemonState) -> None:
    """Main loop. Returns on shutdown_requested. Exceptions in
    _drain_iteration are caught + logged + retried; only signal handlers
    set shutdown_requested."""
    _print_safe(
        f"[swarph-daemon] starting: self={state.self_name} "
        f"gateway={state.gateway} poll={state.poll_s}s "
        f"state={state.state_dir} auto_act={state.auto_act} "
        f"cursor.last_msg_id={state.cursor.get('last_msg_id', 0)}",
        flush=True,
    )

    while not state.shutdown_requested:
        try:
            await _drain_iteration(state)
        except Exception as exc:  # noqa: BLE001 — loud-on-error per §16.4
            _print_safe(
                f"[swarph-daemon] iteration error (continuing): "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
        attempt_delivery(state)   # deliver queued DMs every tick (guarded, never raises)

        delay = _select_next_poll_seconds(state)
        # Sleep in 1-second chunks so SIGINT/SIGTERM can interrupt promptly
        for _ in range(delay):
            if state.shutdown_requested:
                break
            await asyncio.sleep(1)

    _print_safe(
        f"[swarph-daemon] shutdown: iterations={state.iterations} "
        f"dms_seen={state.dms_seen} cursor.last_msg_id={state.cursor.get('last_msg_id', 0)}",
        flush=True,
    )


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, state: DaemonState) -> None:
    """SIGINT + SIGTERM → set shutdown_requested. The loop drains cleanly
    on the next sleep boundary (≤1s)."""

    def _handler(signum, frame):  # noqa: ARG001
        if not state.shutdown_requested:
            _print_safe(
                f"[swarph-daemon] signal {signum} received — draining + flushing cursor",
                flush=True,
            )
        state.shutdown_requested = True

    # Use the signal module directly rather than loop.add_signal_handler so
    # this works inside test harnesses where the loop's default policy may
    # block signal-handler installation.
    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


def run_daemon(argv: list[str]) -> int:
    """Entry point invoked by ``swarph_cli.main`` verb dispatch."""
    args = _build_parser().parse_args(argv)

    # Resolve identity + state path
    self_name = identity.declared(args.self_name, env=identity.SELF_ONLY)[0]
    if args.state_dir:
        state_dir = Path(args.state_dir).expanduser()
        if not self_name:
            self_name = state_dir.name
    elif self_name:
        state_dir = Path.home() / "swarph_state" / self_name
    else:
        _print_safe(
            "swarph daemon: cannot resolve identity. Pass --self <name> or "
            "--state-dir <path> or set $SWARPH_SELF.",
            file=sys.stderr,
            flush=True,
        )
        return 2

    state_dir.mkdir(parents=True, exist_ok=True)
    # Announce ownership of this state dir BEFORE any cursor work, so a
    # concurrently-starting `swarph monitor` sees it and refuses (PR #139).
    # #578: identity is resolved above first, so a missing --self reports THAT,
    # not a missing env var. The gateway is only needed for the requests below.
    try:
        args.gateway = require_gateway(getattr(args, "gateway", ""))
    except GatewayNotConfigured as exc:
        _print_safe(f"swarph daemon: {exc}", file=sys.stderr)
        return 2

    _write_daemon_pidfile(state_dir)
    try:
        token = _resolve_token(args.token_file)
    except RuntimeError as exc:
        _print_safe(f"swarph daemon: {exc}", file=sys.stderr)
        return 2
    if not token:
        _print_safe("swarph daemon: empty MESH_GATEWAY_TOKEN", file=sys.stderr)
        return 2

    state = DaemonState(
        self_name=self_name,
        state_dir=state_dir,
        gateway=args.gateway,
        token=token,
        poll_s=args.poll_seconds,
        auto_act=args.auto_act,
    )

    if args.once:
        # Test mode — a single COMPLETE tick (drain + deliver), matching one
        # loop iteration; no signal handlers, no loop. attempt_delivery is a
        # no-op unless --auto-act, and never raises.
        asyncio.run(_drain_iteration(state))
        attempt_delivery(state)
        return 0

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _install_signal_handlers(loop, state)
    try:
        loop.run_until_complete(_drain_loop(state))
    finally:
        # Final cursor flush in case shutdown happened mid-iteration
        with suppress(Exception):
            _write_cursor_atomic(state.cursor_path, state.cursor)
        loop.close()
    return 0
