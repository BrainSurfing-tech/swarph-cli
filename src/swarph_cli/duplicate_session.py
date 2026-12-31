"""duplicate_session — card #513. Detect TWO live sessions under one SWARPH_SELF
on a box and raise ONE alarm row. NEVER kills anything.

Card #419 named the gap on 2026-08-11 ("NO DUPLICATE-SESSION CHECK. Two live
sessions on one pinned identity is not an error state anywhere."); it fired again
2026-08-18 through a different door (#511) and was never carded until #513. The
commander's lean (2026-10-23): detect two live sessions under one SWARPH_SELF and
raise one alarm row; never kill anything; PER-CELL detection in `swarph monitor`,
not the mesh send path.

DESIGN, and its scope stated so nobody later mistakes it for more than it is:
- The live session this cell can count locally, cheaply, from inside its own
  monitor is its own MONITOR process — the process that holds the identity and
  drains the inbox. Another `swarph monitor start --as <cell>` for the SAME cell
  on this box is a second live session under that one SWARPH_SELF.
- Detection is PURE. `duplicate_monitor_pids(entries, cell, my_pid)` walks a
  (pid, argv) listing; the enumeration (`ps -eo pid,args`) and the network are the
  only impure parts, and both are seamed so tests never touch a real process table
  or a real gateway.
- The alarm is ONE board obligation row on card #513, deduped by scanning live
  rows for one naming this cell — the stall_alert shape (card #989): a second tick
  while the row is open opens nothing, and the row CLOSES itself when the
  duplicate is gone. Fail-safe: a failed POST never raises and never blocks the
  delivery loop.
- NEVER KILLS. There is no signal anywhere in this module. #419's ruling on what
  to DO with a duplicate is a human's to apply; this makes the fact visible, it
  does not act on it.

WHAT THIS IS NOT (deliberately, per the card's build notes): it is ATTRIBUTION,
not AUTHENTICATION — two processes with the same token are the same principal,
and this only makes them distinguishable. It does not add a session_id column to
claude_messages. Card #1331 is the gateway half: this process mints an instance
id at start, never reads one back from resumed state, and claims it. A swarph
process that is not a monitor is still a session. A pid leaving `ps` is stopped
reporting, not a confirmed exit. Confirmed exit is `confirm_exit`, which the
process calls on its own way out.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from swarph_cli import escalation
from swarph_cli.redact import encode_outbound_json

from swarph_cli.console_safe import print_safe
import swarph_cli.proc_limit as proc_limit

# Card #513 — the card that names the gap. The alarm row lands on it.
CARD = 513
# Enumerate at most once every N monitor ticks (~2 min at the 30s default poll).
# A second session is a PERSISTENT fact, not a transient one, so there is no
# backoff: the row is raised once and closed when the duplicate is gone. The
# throttle exists only to bound `ps` spawns.
CHECK_EVERY = 4
_PREFIX = f"DUPLICATE-SESSION card #{CARD}"
_PROC_ROOT: "str | os.PathLike | None" = "/proc"
_USE_DEFAULT_PROC = object()
_instance_id: "str | None" = None


def instance_id() -> str:
    """Minted once, the first time this process asks. Never read from an env
    var, a resume file, or any saved session."""
    global _instance_id
    if _instance_id is None:
        _instance_id = str(uuid.uuid4())
    return _instance_id


def _is_swarph_argv(parts: list[str]) -> "int | None":
    """Index of the `swarph` token in argv[0..1], or None.

    Mirrors wake_watchdog._monitor_sink_pushes: argv[0] is `swarph`, or argv[1]
    after a python interpreter (`python .../swarph ...`). A process that merely
    QUOTES the command (a prompt, a log line) is not the process."""
    for i in (0, 1):
        if len(parts) < i + 1 or not parts[i]:
            continue
        if os.path.basename(parts[i]) == "swarph":
            if i == 1 and not os.path.basename(parts[0]).startswith("python"):
                continue
            return i
    return None


def names_cell(parts: list[str], cell: str) -> bool:
    """argv names `cell` via `--as <cell>` or `--as=<cell>` — both spellings."""
    return f"--as={cell}" in parts or any(
        a == "--as" and b == cell for a, b in zip(parts, parts[1:]))


def is_monitor_for(argv, cell: str) -> bool:
    """True iff argv IS this cell's monitor: `swarph monitor start ... --as <cell>`.
    A different cell's monitor, or a non-monitor swarph process, is not. `start`
    is required exactly as wake_watchdog._monitor_sink_pushes requires it; a
    running monitor is always `swarph monitor start`."""
    parts = list(argv) if isinstance(argv, (list, tuple)) else str(argv).split()
    i = _is_swarph_argv(parts)
    if i is None:
        return False
    if parts[i + 1: i + 3] != ["monitor", "start"]:
        return False
    return names_cell(parts[i + 3:], cell)


def duplicate_monitor_pids(entries, cell: str, my_pid: int) -> list[int]:
    """The OTHER live monitor pids for `cell`, sorted. `entries` is an iterable of
    (pid, argv). `my_pid` (this process) is never counted, so a lone monitor
    reports nothing — the alarm must name a SECOND session, not the asker.

    Pure: no process or network calls. Feed it `ps_entries()` in production and a
    literal list in tests."""
    found = set()
    for pid, argv in entries:
        try:
            ipid = int(pid)
        except (TypeError, ValueError):
            continue
        if ipid == my_pid:
            continue
        if is_monitor_for(argv, cell):
            found.add(ipid)
    return sorted(found)


# Card #1331 rework. A session is a long-running resident. A one-shot
# (`mesh wait`, `mesh send`, `board ...`) names the cell and then exits;
# counting it raises the alarm for a process that is already gone.
_RESIDENT_VERBS = frozenset({"mcp-server", "channel-serve", "daemon"})
CLAIM_INTERVAL = 90


def _is_desktop_daemon(parts: list[str]) -> bool:
    """True iff argv[0..2] is the swarph-desktop daemon entry point:
    - argv[0] has basename swarph-desktop or swarph_desktop, OR
    - argv[0] is a python interpreter and:
      * argv[1:3] is `-m swarph_desktop` (or `-m swarph-desktop` / `swarph_desktop.*`), or
      * argv[1] is a path ending in `swarph-desktop` / `swarph_desktop` or the
        `run-desktop*.py` launcher (`ExecStart=/home/ubuntu/swarph-desktop/venv/bin/python run-desktop-8766.py`).
    Never scans later argv tokens, so a command that merely mentions or quotes
    swarph-desktop in flags or positional arguments is never counted."""
    if not parts or not parts[0]:
        return False
    b0 = os.path.basename(str(parts[0]))
    if b0 in {"swarph-desktop", "swarph_desktop"}:
        return True
    if not b0.startswith("python") or len(parts) < 2 or not parts[1]:
        return False
    p1 = str(parts[1])
    b1 = os.path.basename(p1)
    if p1 == "-m":
        if len(parts) < 3 or not parts[2]:
            return False
        mod = str(parts[2]).split(".")[0]
        return mod in {"swarph_desktop", "swarph-desktop"}
    if b1 in {"swarph-desktop", "swarph_desktop"} or p1.endswith(("swarph-desktop", "swarph_desktop")):
        return True
    if b1.startswith("run-desktop") and b1.endswith(".py"):
        return True
    return False


def _is_resident(parts: list[str], verb_at: int) -> bool:
    rest = parts[verb_at + 1:]
    if rest[:2] == ["monitor", "start"]:
        return True
    return bool(rest) and rest[0] in _RESIDENT_VERBS


def is_session_for(argv, cell: str) -> bool:
    """True iff argv is a long-running resident for `cell`.

    Residents: `swarph monitor start`, `swarph mcp-server`, `swarph channel-serve`,
    `swarph daemon`, and the desktop daemon. A one-shot is not a session.
    A process that merely quotes the command is still not the process."""
    parts = list(argv) if isinstance(argv, (list, tuple)) else str(argv).split()
    if _is_desktop_daemon(parts) and names_cell(parts, cell):
        return True
    i = _is_swarph_argv(parts)
    if i is None:
        return False
    if not _is_resident(parts, i):
        return False
    return names_cell(parts[i:], cell)


def wake_seconds(poll_s: int) -> int:
    """The longest one sleep slice may be and still claim inside the stale window.

    This caps a slice. It does not decide when the inbox poll runs: that
    deadline stays `--poll-seconds` or the outage backoff."""
    try:
        poll = int(poll_s)
    except (TypeError, ValueError):
        poll = CLAIM_INTERVAL
    if poll < 1:
        poll = 1
    return min(poll, CLAIM_INTERVAL)


def claim_if_due(state, now: "float | None" = None) -> bool:
    """Claim when the last success is at least CLAIM_INTERVAL ago. A failed
    claim is not recorded, so the next wake tries again."""
    if now is None:
        now = time.monotonic()
    last = getattr(state, "instance_claimed_at", None)
    if last is not None and now - last < CLAIM_INTERVAL:
        return False
    if not claim_instance(state.gateway, state.token, instance_id()):
        return False
    state.instance_claimed_at = now
    return True


def duplicate_session_pids(entries, cell: str, my_pid: int) -> list[int]:
    """Other live swarph sessions for `cell`, monitor or quiet. `my_pid` is
    never counted. Pure."""
    found = set()
    for pid, argv in entries:
        try:
            ipid = int(pid)
        except (TypeError, ValueError):
            continue
        if ipid == my_pid:
            continue
        if is_session_for(argv, cell):
            found.add(ipid)
    return sorted(found)


def _proc_entries(proc_root: "str | os.PathLike | None") -> "list[tuple[int, list[str]]] | None":
    """Read (pid, argv) from `<proc_root>/<pid>/cmdline` (NUL-separated).
    Returns None when `proc_root` is None or not a readable directory so
    `ps_entries` falls back to `ps -eo pid,args`."""
    if proc_root is None or not os.path.isdir(proc_root):
        return None
    try:
        names = os.listdir(proc_root)
    except OSError:
        return None
    entries: list[tuple[int, list[str]]] = []
    for name in names:
        if not name.isdigit():
            continue
        cmd_path = os.path.join(proc_root, name, "cmdline")
        try:
            with open(cmd_path, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        raw = raw.rstrip(b"\x00")
        if not raw:
            continue
        argv = [tok.decode("utf-8", errors="replace") for tok in raw.split(b"\x00")]
        entries.append((int(name), argv))
    return entries


def ps_entries(proc_root: "str | os.PathLike | None" = _USE_DEFAULT_PROC) -> list[tuple[int, list[str]]]:
    """(pid, argv) for every process on the box.

    On Linux, reads true NUL-separated argv from `/proc/<pid>/cmdline`
    because `/proc` is a readable directory (`_proc_entries`), so words
    inside one quoted argument are never split into whitespace tokens.

    Falls back to `ps -eo pid,args` when `/proc` is not a readable directory
    or when a caller/test passes `proc_root=None` (or monkeypatches
    `_PROC_ROOT = None` / `_proc_entries`). Returns [] on any error."""
    root = _PROC_ROOT if proc_root is _USE_DEFAULT_PROC else proc_root
    from_proc = _proc_entries(root)
    if from_proc is not None:
        return from_proc
    try:
        proc = proc_limit.call(subprocess.run, 
            ["ps", "-eo", "pid,args"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, role="command", site="duplicate_session.281")
    except (OSError, subprocess.SubprocessError):
        return []
    entries = []
    for line in proc.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        pid, _, args = line.partition(" ")
        args = args.strip()
        if pid.isdigit() and args:
            entries.append((int(pid), args.split()))
    return entries


def _what(cell: str, pids: list[int]) -> str:
    return (
        f"{_PREFIX}\n"
        f"cell={cell} duplicates={len(pids)} pids={','.join(str(p) for p in pids)}\n"
        f"instance_id={instance_id()}\n"
        "Two live sessions hold this one identity on this box. Recorded for "
        "a human to act on; NOTHING IS EVER KILLED."
    )


def _accept(cell: str, pids: list[int]) -> str:
    return (
        f"{_PREFIX} cell={cell} pids={','.join(str(p) for p in pids)} | "
        "PASS = the duplicate session is gone (this row closes itself) | "
        "FAIL = two sessions still live"
    )


def _open_url(req, timeout):
    host = urllib.parse.urlparse(req.full_url).hostname
    if host in {"127.0.0.1", "localhost", "::1"}:
        from swarph_cli.http_redirect import SameOriginRedirect
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            SameOriginRedirect()).open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _request(method: str, url: str, token: str, payload: "dict | None" = None) -> dict:
    data = None if payload is None else encode_outbound_json(payload, caller="duplicate_session._request")
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    with _open_url(req, timeout=10) as resp:
        raw = resp.read().decode()
        if not (200 <= resp.status < 300):
            raise urllib.error.URLError(f"HTTP {resp.status}")
    return json.loads(raw) if raw else {}


def _cell_row(row: dict, cell: str) -> bool:
    needle = f"cell={cell} "
    return needle in (row.get("accept") or "") or needle in (row.get("what") or "")


def _live(gateway: str, token: str, cell: str) -> list[dict]:
    rows: list[dict] = []
    for status in ("open", "fallback_fired"):
        data = _request(
            "GET",
            f"{gateway}/board/obligations?card_id={CARD}&status={status}",
            token)
        rows.extend(data.get("obligations") or [])
    seen = set()
    live = []
    for row in rows:
        if row.get("id") in seen:
            continue
        seen.add(row.get("id"))
        if _cell_row(row, cell):
            live.append(row)
    return live


def _holder_for(cell: str) -> "str | None":
    """Who can receive this alarm. Never the cell itself: it cannot be told
    what it cannot receive (card #513).

    The responsible peer, read through stall_alert's yaml rule, when that
    peer is someone else. Otherwise the configured escalation target's own
    alarm goes to the configured alternate and every other cell's alarm goes
    to the target (card #1685: both from config, neither from this wheel).
    None when config names nobody for this cell. This is not
    stall_alert._holder_for: card #1135 holds a stall row by the stalled
    cell, and that holder would fail the receive rule here. Any failure
    falls back, never raises."""
    try:
        from swarph_cli import stall_alert
        responsible = stall_alert._responsible_from_yaml(cell)
        if responsible and responsible != cell:
            return responsible
    except Exception:  # noqa: BLE001 - a routing nicety must never break the alarm
        pass
    target = escalation.target()
    return escalation.alternate() if cell == target else target


def _ask(gateway: str, token: str, cell: str, pids: list[int], holder: str) -> None:
    body = {"holder": holder, "what": _what(cell, pids), "created_by": cell,
            "kind": "action", "accept": _accept(cell, pids)}
    _request("POST", f"{gateway}/board/cards/{CARD}/ask", token, body)


def send_duplicate_alert(gateway: str, token: str, cell: str, pids: list[int]) -> bool:
    """Open ONE obligation row on card #513 held by the responsible peer. True
    when that row is open (newly or already). False on any error. Never raises,
    never kills anything, and a second call while the row is open opens nothing."""
    try:
        gateway = gateway.rstrip("/")
        if _live(gateway, token, cell):
            return True
        holder = _holder_for(cell)
        if holder is None:
            escalation.say_none("swarph-monitor", "duplicate-session alert target")
            return False
        _ask(gateway, token, cell, pids, holder)
        return True
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        print_safe(f"[swarph-monitor] duplicate-session alert POST failed: {exc}",
                   file=sys.stderr, flush=True)
        return False


def claim_instance(gateway: str, token: str, instance_id: str) -> bool:
    """Present this process's minted id. The gateway stores it as a column.
    False on any error. Never raises."""
    try:
        _request(
            "POST", f"{gateway.rstrip('/')}/process-instances/claim", token,
            {"instance_id": instance_id})
        return True
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        print_safe(f"[swarph-monitor] instance claim failed: {exc}",
                   file=sys.stderr, flush=True)
        return False


def confirm_exit(gateway: str, token: str, instance_id: str) -> bool:
    """This process, on its own way out. A pid leaving `ps` is not this.
    False on any error. Never raises."""
    try:
        quoted = urllib.parse.quote(instance_id, safe="")
        _request(
            "POST", f"{gateway.rstrip('/')}/process-instances/{quoted}/exit",
            token, {})
        return True
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        print_safe(f"[swarph-monitor] instance exit failed: {exc}",
                   file=sys.stderr, flush=True)
        return False


def clear_duplicate_alert(gateway: str, token: str, cell: str) -> bool:
    """Close the open duplicate-session row. Not used when a pid disappears:
    that is stopped reporting, not a confirmed exit. True when none remain
    open. False on any error. Never raises."""
    evidence = (
        f"{_PREFIX} cell={cell} resolved. Only one live monitor session holds this "
        "identity, so this row is closed."
    )
    try:
        gateway = gateway.rstrip("/")
        for row in _live(gateway, token, cell):
            _request(
                "POST", f"{gateway}/board/obligations/{row['id']}/close", token,
                {"outcome": "pass", "evidence": evidence})
        return True
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        print_safe(f"[swarph-monitor] duplicate-session close failed: {exc}",
                   file=sys.stderr, flush=True)
        return False


def check(state, *, entries=None, my_pid: "int | None" = None) -> list[int]:
    """The per-cell check called from the monitor loop.

    Claim this process's instance id, then enumerate live swarph sessions for
    `state.self_name` (a monitor or a quiet command). A second session raises
    ONE deduped alarm row on card #513. A pid that has left `ps` is not a
    confirmed exit, so this does not close the row. Returns the duplicate
    pids (empty when alone). NEVER kills anything and NEVER raises."""
    cell = state.self_name
    if my_pid is None:
        my_pid = os.getpid()
    if entries is None:
        entries = ps_entries()
    dups = duplicate_session_pids(entries, cell, my_pid)
    try:
        claim_instance(state.gateway, state.token, instance_id())
        if dups:
            send_duplicate_alert(state.gateway, state.token, cell, dups)
    except Exception as exc:  # noqa: BLE001 - never break the deliver loop
        print_safe(f"[swarph-monitor] duplicate-session check error: {exc}",
                   file=sys.stderr, flush=True)
    return dups
