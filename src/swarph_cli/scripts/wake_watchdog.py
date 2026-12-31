"""IMMUNE (cell watchdog), card #729. Every pass, a cell with nobody reading its inbox is an outage.

One alert per outage, then again every REALERT_SECONDS while it stays dead.
A live watcher clears it, so the next gap can alert again.
When the dead cell is this unit's own --as identity, the alert is one
commander-held row, not a DM to the cell (card #1256).

Process-inspection boundaries:
- On Linux (`/proc`), `main()` reads genuine NUL-split argv vectors from
  `<proc_root>/<pid>/cmdline`, parses each anchored `monitor` candidate once per
  scan snapshot with `monitor._build_parser()`, and reuses the results across
  every cell and follow-up lookup.
- Where genuine argv is unavailable (no `/proc`), `_process_cmdlines()` returns
  `_FlattenedCmdline` lines; `main()`, `scan()`, and `_watching()` silently
  credit no monitor push sink for them (leaving stderr unchanged), and
  `_waits_on` is unchanged.
- Plain `str` entries passed directly to `scan()` or `_watching()` represent
  `shlex`-quoted argv strings (recoverable token boundaries), never unquoted
  `ps` output.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fnmatch
import io
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterable
import swarph_cli.proc_limit as proc_limit

try:
    import fcntl
except ImportError:  # Windows has no flock; the mint lock is a no-op there.
    fcntl = None

GAP_SECONDS = 60
WAIT_REARM_GRACE = 600
REALERT_SECONDS = 6 * 60 * 60
MAX_CONSECUTIVE_LIST_FAILURES = 15
MAX_SEND_ATTEMPTS = 3
SUBPROCESS_TIMEOUT = 30


def writer_verdict(*, reader_alive: bool, monitor_rc: int) -> str:
    """The heartbeat is the reader. The pull monitor is the writer of inbox.log.

    A live reader with monitor status 2 is writer-down. A live monitor with a
    fresh heartbeat is healthy. This does not start a process.
    """
    if not reader_alive:
        return "reader-down"
    if monitor_rc == 2:
        return "writer-down"
    return "healthy"


def writer_transition(down: bool, rec: dict) -> bool:
    """True only on the edge into writer-down.

    A healthy pass clears the flag. A down pass does not set it: the caller
    marks the alert only after the DM returns 0, so a lost send is retried.
    """
    if not down:
        rec["writer_down"] = False
        return False
    return not bool(rec.get("writer_down"))


def supervisor_from_cgroup(text: str | None) -> str:
    """The unit leaf of a cgroup listing, the same rule monitor status uses.

    A swarph-monitor service, including the non-template names
    swarph-monitor.service and swarph-monitor-<cell>.service, is the
    supervisor. user@<uid>.service is the session manager, not one.
    Anything else is unsupervised.
    """
    if not text:
        return "unsupervised"
    for line in text.splitlines():
        leaf = line.rsplit("/", 1)[-1].strip()
        if not leaf.endswith(".service") or leaf.startswith("user@"):
            continue
        if leaf.startswith("swarph-monitor"):
            return leaf
    return "unsupervised"


def writer_alert(cell: str, recorded: str | None, *, owned: bool = False) -> str:
    """Name the supervisor recorded at start, or the enabled template unit."""
    who = _alert_supervisor(recorded)
    if who == "unsupervised" and owned:
        who = f"swarph-monitor@{cell}.service"
    if who == "unsupervised":
        return f"{cell}: writer-down, unsupervised"
    return f"{cell}: writer-down, supervised by {who}"


def systemd_owns_monitor(cell: str, run=None) -> bool:
    """True when either scope has an enabled swarph-monitor@<cell> unit.

    That result is part of the writer-down alert when the cgroup names no
    swarph-monitor leaf. This function does not start a process.
    """
    unit = f"swarph-monitor@{cell}.service"
    runner = run if run is not None else subprocess.run
    owned = False
    for argv in (
        ["systemctl", "is-enabled", unit],
        ["systemctl", "--user", "is-enabled", unit],
    ):
        try:
            proc = runner(argv, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False,
                          timeout=SUBPROCESS_TIMEOUT)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
        if proc.returncode == 0:
            owned = True
    return owned


def enforce_writers(cells: dict[str, str], *, status, run=None,
                    state: dict | None = None) -> list[str]:
    """Cells that just transitioned to writer-down.

    Both systemd scopes are still checked. Nothing here starts a monitor.
    Supervision stays with the unit. One name is returned per down edge.
    """
    alert = []
    state = state if state is not None else {}
    for name, inbox in cells.items():
        if not _channel_alive(inbox):
            continue
        try:
            rc = int(status(name))
        except (TypeError, ValueError, OSError):
            continue
        rec_owned = systemd_owns_monitor(name, run=run)
        verdict = writer_verdict(reader_alive=True, monitor_rc=rc)
        rec = _cell_rec(state, name)
        rec["systemd_owned"] = rec_owned
        if writer_transition(verdict == "writer-down", rec):
            alert.append(name)
    return alert


def _channel_alive(inbox: str, now: float | None = None, *,
                   cell: str | None = None, proc_root: Path | None = None) -> bool:
    """A channel server writes channel_heartbeat.json beside the inbox every 60 s.

    `swarph channel-serve` takes no inbox argument, so no command line names the
    path. A fresh timestamp is not enough where the process parent can be read
    (Linux /proc, or a fixture standing in for it): the recorded pid must still
    be alive, and that pid's parent must be this cell's claude session. A
    reused pid, or a live server whose parent is not the session, is dead.

    Where the parent cannot be read (no proc tree, as on Windows), a fresh
    heartbeat with a live pid counts as alive. Card #1256, rework #2733.
    """
    hb = Path(inbox).parent / "channel_heartbeat.json"
    try:
        payload = json.loads(hb.read_text(encoding="utf-8"))
        ts = float(payload.get("ts") or 0)
        pid = int(payload.get("pid") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    if (time.time() if now is None else now) - ts >= 180:
        return False
    if payload.get("status") == "DEAF":
        from swarph_cli.channel import channel_reason

        who = cell or Path(inbox).parent.parent.name
        reason = channel_reason(payload.get("reason"), "channel refused")
        print(f"wake_watchdog: {who} channel DEAF — {reason}", file=sys.stderr)
        return False
    root = _resolve_proc_root(proc_root)
    if not _parent_readable(root):
        return _pid_alive_host(pid)
    who = cell or Path(inbox).parent.parent.name
    if not _pid_alive(pid, root):
        return False
    return _parent_is_cell_session(pid, who, root)


def _resolve_proc_root(proc_root: Path | None) -> Path:
    if proc_root is not None:
        return proc_root
    override = os.environ.get("WAKE_WATCHDOG_PROC", "").strip()
    if override:
        return Path(override)
    return Path("/proc")


def _parent_readable(proc_root: Path) -> bool:
    """True when a proc tree is there to read the parent from."""
    try:
        return proc_root.is_dir()
    except OSError:
        return False


def _pid_alive_host(pid: int) -> bool:
    """Whether `pid` is a live process, without a proc tree.

    Windows `os.kill(pid, 0)` terminates the process, so that platform uses
    OpenProcess. A permission error means the process exists.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            kernel.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_alive(pid: int, proc_root: Path) -> bool:
    if pid <= 0:
        return False
    try:
        return (proc_root / str(pid)).is_dir()
    except OSError:
        return False


def _read_ppid(pid: int, proc_root: Path) -> int | None:
    try:
        data = (proc_root / str(pid) / "stat").read_text(encoding="utf-8")
        after = data[data.rfind(")") + 2:].split()
        return int(after[1])
    except (OSError, ValueError, IndexError):
        return None


def _read_proc_argv(path: Path) -> list[str]:
    """Read NUL-separated argv from a proc cmdline file, preserving empty args."""
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    if raw.endswith(b"\0"):
        raw = raw[:-1]
    return raw.decode("utf-8", "replace").split("\0")


def _proc_cmdlines(proc_root: Path) -> list[list[str]]:
    """Read genuine argv vectors from `<proc_root>/<pid>/cmdline`."""
    cmdlines: list[list[str]] = []
    try:
        entries = sorted(proc_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        argv = _read_proc_argv(entry / "cmdline")
        if argv:
            cmdlines.append(argv)
    return cmdlines


class _FlattenedCmdline:
    """Flattened `ps -eo args` line when `/proc` is unavailable.

    Token boundaries are lost, so monitor push sinks are unverifiable and
    never credited from this type.
    """
    __slots__ = ("text",)

    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return f"_FlattenedCmdline({self.text!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _FlattenedCmdline):
            return self.text == other.text
        return NotImplemented


def _process_cmdlines(proc_root: Path | None = None) -> list[list[str]] | list[_FlattenedCmdline]:
    """Read genuine argv vectors on Linux `/proc`, else fall back to `ps`.

    Non-Linux hosts (e.g. macOS) lack `/proc` and fall back to
    `_FlattenedCmdline` wrapping `ps -eo args` lines, where whitespace inside
    argument values cannot be distinguished from flag boundaries.
    """
    root = _resolve_proc_root(proc_root)
    if _parent_readable(root):
        return _proc_cmdlines(root)
    return [_FlattenedCmdline(line) for line in _listing(["ps", "-eo", "args"]).splitlines()]


def _read_cmdline(pid: int, proc_root: Path) -> list[str]:
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [part for part in raw.decode("utf-8", "replace").split("\0") if part]


def _flag(argv: list[str], flag: str) -> str | None:
    prefix = flag + "="
    for index, arg in enumerate(argv):
        if arg == flag and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith(prefix):
            return arg[len(prefix):]
    return None


def _cell_spec(cell: str) -> tuple[str, str, str] | None:
    """(yaml stem, role, session id) for the mesh peer `cell`, or None.

    The spawn name is the file stem (`lab.yaml` → `swarph spawn lab`).
    The role is the claude `--name`. The session id is the pinned resume.
    """
    from swarph_cli.cell import CellError, cells_dir, load_cell

    root = cells_dir()
    if not root.is_dir():
        return None
    for path in sorted(root.glob("*.yaml")):
        try:
            loaded = load_cell(path)
        except (OSError, ValueError, CellError):
            continue
        if getattr(loaded, "name", None) == cell:
            return path.stem, loaded.role or "", loaded.session_id or ""
    return None


def _parent_is_cell_session(pid: int, cell: str, proc_root: Path) -> bool:
    """True when pid's parent is claude for this cell's session.

    A pinned session_id must be the parent's `--resume` or `--session-id`.
    With no pin, `--name` may be the cell yaml's name or its role.
    science-claude's pane is `--name science-claude` while its role is
    `science` (card #1262). Any other parent, including a live pid reused
    by an unrelated process, is not the session.
    """
    ppid = _read_ppid(pid, proc_root)
    if not ppid:
        return False
    argv = _read_cmdline(ppid, proc_root)
    if not argv or Path(argv[0]).name != "claude":
        return False
    spec = _cell_spec(cell)
    if spec is None:
        return False
    _stem, role, session_id = spec
    if session_id:
        return (_flag(argv, "--resume") == session_id
                or _flag(argv, "--session-id") == session_id)
    named = _flag(argv, "--name")
    if not named:
        return False
    return named == cell or bool(role) and named == role


def _format_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(
        ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _dead_since(inbox: str, rec: dict) -> str:
    """The heartbeat timestamp, else the moment the watchdog first missed the cell."""
    ts = 0.0
    try:
        raw = json.loads(
            (Path(inbox).parent / "channel_heartbeat.json").read_text(encoding="utf-8")
        ).get("ts")
        ts = float(raw or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        ts = 0.0
    if ts <= 0:
        try:
            ts = float((rec or {}).get("missing_since") or 0)
        except (TypeError, ValueError):
            ts = 0.0
    if ts <= 0:
        return "unknown"
    return _format_ts(ts)


def commander_alert(cell: str, since: str) -> str:
    """The commander-held row. The spawn word is the cell yaml's stem."""
    spec = _cell_spec(cell)
    if spec is None:
        spawn, pane = cell, cell
    else:
        stem, role, _session = spec
        spawn = stem or cell
        pane = role or stem or cell
    return (f"{cell} DM wake dead since {since}; "
            f"fix: /mcp reconnect in the {pane} pane, or swarph spawn {spawn}")


def _clock() -> float:
    raw = os.environ.get("WAKE_WATCHDOG_NOW", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return time.time()


def _waiter_just_delivered(inbox: str, now: float | None = None) -> bool:
    """`swarph mesh wait --once` writes wait_cursor.json beside the inbox when it
    delivers, then exits. The cell re-arms only after acting on the DM, which can
    take minutes; inside that window no waiter is running but the wake is not dead.
    """
    try:
        mtime = (Path(inbox).parent / "wait_cursor.json").stat().st_mtime
    except OSError:
        return False
    age = (time.time() if now is None else now) - mtime
    return 0 <= age < WAIT_REARM_GRACE  # a future mtime is not a delivery


def _watching(
    inbox: str,
    cmdlines: Iterable[str | list[str] | tuple[str, ...] | _FlattenedCmdline] | _ProcessSnapshot,
    *,
    cell: str | None = None,
    proc_root: Path | None = None,
) -> bool:
    """A reader is tail or dm_notify_filter with the inbox path as its own argument,
    a channel server whose heartbeat is fresh and whose parent is the cell's
    claude session, a one-shot `swarph mesh wait` for this cell (running, or
    delivered within WAIT_REARM_GRACE), or the cell's own monitor running with
    a `tmux:`, `muse:`, or `codex:` push sink.

    A process that merely mentions the path (a prompt, a log line) is not a reader.
    """
    who = cell or Path(inbox).parent.parent.name
    if _channel_alive(inbox, cell=who, proc_root=proc_root) or _waiter_just_delivered(inbox):
        return True
    snapshot = cmdlines if isinstance(cmdlines, _ProcessSnapshot) else _snapshot_cmdlines(cmdlines)
    if snapshot.has_push_monitor(who):
        return True
    for parts in snapshot.word_entries:
        if _waits_on(parts, who):
            return True
        if inbox not in parts:
            continue
        if any(os.path.basename(p) == "tail" for p in parts):
            return True
        if any(p.endswith("dm_notify_filter") or p.endswith("dm_notify_filter.py") for p in parts):
            return True
    return False


def _swarph_subcommand(parts: list[str]) -> list[str]:
    """Strip the real swarph entry point, never search for one inside argv."""
    if not parts:
        return []
    executable = os.path.basename(parts[0])
    if executable == "swarph":
        return parts[1:]
    if not executable.startswith("python"):
        return []
    if parts[1:3] == ["-m", "swarph_cli"]:
        return parts[3:]
    if len(parts) > 1 and os.path.basename(parts[1]) == "swarph":
        return parts[2:]
    return []


_PUSH_SINK_PREFIXES = ("tmux:", "muse:", "codex:", "grok-leader:")


def _is_push_sink(value: str) -> bool:
    return any(
        value.startswith(prefix) and len(value) > len(prefix)
        for prefix in _PUSH_SINK_PREFIXES
    )


def _parse_monitor_start(
    rest: list[str],
    *,
    parser: argparse.ArgumentParser | None = None,
) -> tuple[str | None, list[str]] | None:
    """Parse `swarph monitor` start flags via `monitor._build_parser()`."""
    if parser is None:
        from swarph_cli.commands import monitor

        parser = monitor._build_parser()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ns, extra = parser.parse_known_args(["start", *rest])
    except SystemExit:
        return None
    if extra:
        return None
    if getattr(ns, "command", None) != "start":
        return None
    return (getattr(ns, "self_name", None), list(getattr(ns, "deliver", None) or ()))


def _resolve_push_monitor_cells(candidates: tuple[list[str], ...]) -> frozenset[str]:
    if not candidates:
        return frozenset()
    from swarph_cli.commands import monitor

    parser = monitor._build_parser()
    cells: set[str] = set()
    for rest in candidates:
        parsed = _parse_monitor_start(rest, parser=parser)
        if parsed is None:
            continue
        effective_as, delivers = parsed
        if effective_as and any(_is_push_sink(s) for s in delivers):
            cells.add(effective_as)
    return frozenset(cells)


class _ProcessSnapshot:
    """Materialized process snapshot with lazy once-per-snapshot monitor parsing."""

    __slots__ = ("word_entries", "monitor_candidates", "_push_cells")

    def __init__(
        self,
        word_entries: tuple[list[str], ...],
        monitor_candidates: tuple[list[str], ...],
    ) -> None:
        self.word_entries = word_entries
        self.monitor_candidates = monitor_candidates
        self._push_cells: frozenset[str] | None = None

    def has_push_monitor(self, cell: str) -> bool:
        if not cell:
            return False
        if self._push_cells is None:
            self._push_cells = _resolve_push_monitor_cells(self.monitor_candidates)
        return cell in self._push_cells


def _snapshot_cmdlines(
    cmdlines: Iterable[str | list[str] | tuple[str, ...] | _FlattenedCmdline],
) -> _ProcessSnapshot:
    """Materialize process entries once for reuse across cells and follow-ups."""
    word_entries: list[list[str]] = []
    monitor_candidates: list[list[str]] = []
    for cmd in cmdlines:
        if isinstance(cmd, _FlattenedCmdline):
            word_entries.append(cmd.text.split())
            continue
        if isinstance(cmd, str):
            word_entries.append(cmd.split())
            try:
                argv = shlex.split(cmd)
            except ValueError:
                argv = []
        else:
            argv = list(cmd)
            word_entries.append(argv)
        args = _swarph_subcommand(argv)
        if args[:2] == ["monitor", "start"]:
            monitor_candidates.append(args[2:])
    return _ProcessSnapshot(tuple(word_entries), tuple(monitor_candidates))


def _monitor_sink_pushes(parts: list[str], cell: str) -> bool:
    """A running `swarph monitor`, started with effective `--as <cell>` and a
    `tmux:`, `muse:`, or `codex:` push sink, is a wake path.

    The monitor's push sink injects the wake into the cell's pane or session;
    card #961 measured that a cell cannot wake its own session, so this sink is
    the only path that actually STARTS a turn. It names the cell, not the inbox
    path, so it is checked before the inbox-path gate. Observation only: the
    watchdog never starts a monitor. A process that merely quotes the command (a
    prompt, a log line) is not the monitor -- it must BE swarph running the
    monitor for this cell with a `tmux:`, `muse:`, or `codex:` deliver sink.

    Arguments are parsed with `monitor._build_parser()` so `argparse`
    abbreviations (such as `--a`), `--` handling, and error exits match the
    real CLI. Callers must pass genuine tokenized argv vectors (never
    flattened `ps` text).
    """
    args = _swarph_subcommand(parts)
    if args[:2] != ["monitor", "start"]:
        return False
    parsed = _parse_monitor_start(args[2:])
    if parsed is None:
        return False
    effective_as, delivers = parsed
    return bool(effective_as) and effective_as == cell and any(_is_push_sink(s) for s in delivers)


def _waits_on(parts: list[str], cell: str) -> bool:
    """`swarph mesh wait --once --as <cell>` names the cell, not the inbox path.

    copilot wakes on this waiter's exit (card #387). The process must invoke
    swarph itself, so a prompt that quotes the command is not a reader.
    """
    args = _swarph_subcommand(parts)
    if args[:2] != ["mesh", "wait"]:
        return False
    rest = args[2:]
    named = f"--as={cell}" in rest or any(
        a == "--as" and b == cell for a, b in zip(rest, rest[1:]))
    return "--once" in rest and named


def _cron_watched(name: str, crontab: str) -> bool:
    """An active crontab line that runs dm_wake.py for this cell is its poller."""
    for line in crontab.splitlines():
        body = line.strip()
        if not body or body.startswith("#"):
            continue
        if name in body and "dm_wake.py" in body:
            return True
    return False


def _timer_watched(name: str, timers: Iterable[str]) -> bool:
    needle = f"swarph-codex-waker@{name}.timer"
    return any(needle in line for line in timers)


def _cell_rec(state: dict, name: str) -> dict:
    rec = state.get(name)
    if not isinstance(rec, dict):
        rec = {}
        state[name] = rec
    return rec


def _log_reset(who: str, key: str, raw: object) -> None:
    print(
        f"wake_watchdog: resetting non-numeric {key} for {who}: {raw!r}",
        file=sys.stderr, flush=True)


def _state_float(rec: dict, key: str, who: str) -> float | None:
    """A numeric state field, or None. A non-numeric value is reset and logged."""
    raw = rec.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        _log_reset(who, key, raw)
        rec[key] = None
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        _log_reset(who, key, raw)
        rec[key] = None
        return None


def _read_clock(rec: dict, key: str, who: str) -> tuple[float | None, bool]:
    """The clock value, and whether a non-numeric value was just reset."""
    raw = rec.get(key)
    value = _state_float(rec, key, who)
    return value, raw is not None and value is None


def _reset_list_failures(rec: dict, who: str) -> None:
    raw = rec.get("list_failures")
    if raw is None:
        return
    if isinstance(raw, bool):
        _log_reset(who, "list_failures", raw)
        rec["list_failures"] = 0
        return
    try:
        int(raw)
    except (TypeError, ValueError):
        _log_reset(who, "list_failures", raw)
        rec["list_failures"] = 0


def _attempt_slot(rec: dict, bucket: str, channel: str) -> dict:
    attempts = rec.get(bucket)
    if not isinstance(attempts, dict):
        attempts = {}
        rec[bucket] = attempts
    slot = attempts.get(channel)
    if not isinstance(slot, dict):
        slot = {}
        attempts[channel] = slot
    return slot


def _slot_count(slot: dict) -> int:
    raw = slot.get("count")
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        _log_reset("send", "count", raw)
        slot["count"] = 0
        return 0


def _slot_at(slot: dict) -> float | None:
    raw = slot.get("at")
    if raw is None:
        return None
    if isinstance(raw, bool):
        _log_reset("send", "at", raw)
        slot["at"] = None
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        _log_reset("send", "at", raw)
        slot["at"] = None
        return None


def _attempt_fresh(slot: dict, now: float) -> bool:
    at = _slot_at(slot)
    if at is None:
        return False
    return (now - at) < REALERT_SECONDS


def _success_holds(slot: dict, now: float) -> bool:
    """A successful send is not retried until REALERT_SECONDS has passed."""
    return slot.get("ok") is True and _attempt_fresh(slot, now)


def _failure_capped(slot: dict, now: float) -> bool:
    """Three failures inside the window wait out REALERT_SECONDS."""
    return (_slot_count(slot) >= MAX_SEND_ATTEMPTS
            and slot.get("ok") is not True
            and _attempt_fresh(slot, now))


def _begin_attempt(slot: dict, now: float) -> None:
    count = _slot_count(slot)
    if not _attempt_fresh(slot, now):
        count = 0
    slot["count"] = count + 1
    slot["at"] = now
    slot["ok"] = False


def _finish_attempt(slot: dict, ok: bool) -> None:
    slot["ok"] = bool(ok)
    if ok:
        slot["count"] = 0


def _dispatch_attempt(slot: dict, now: float, send: Callable[[], bool],
                      state_path: Path, state: dict, *,
                      hold_success: bool) -> str:
    """Send once. Returns ok, held, capped, or retry.

    A non-zero exit is retried on the next pass until MAX_SEND_ATTEMPTS,
    then the caller waits REALERT_SECONDS. A successful send is not retried
    inside that window when hold_success is set. The attempt is recorded
    before the send so a stored-then-failed call still counts toward the cap.
    """
    if hold_success and _success_holds(slot, now):
        return "held"
    if _failure_capped(slot, now):
        return "capped"
    _begin_attempt(slot, now)
    save_state(state_path, state)
    ok = bool(send())
    _finish_attempt(slot, ok)
    save_state(state_path, state)
    if ok:
        return "ok"
    if _failure_capped(slot, now):
        return "capped"
    return "retry"


@contextlib.contextmanager
def _mint_lock(state_path: Path):
    """One self-outage mint at a time across overlapping passes."""
    if fcntl is None:
        yield
        return
    lock_path = Path(str(state_path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def scan(cells: dict[str, str],
         cmdlines: Iterable[str | list[str] | tuple[str, ...] | _FlattenedCmdline] | _ProcessSnapshot,
         state: dict, now: float, *, gap: float = GAP_SECONDS,
         timers: Iterable[str] = (), crontab: str = "",
         proc_root: Path | None = None) -> list[str]:
    """Return the cells that should be alerted on this pass.

    The first pass after GAP_SECONDS is the down edge. While the wake stays
    dead, another alert is due every REALERT_SECONDS, measured from alerted_at.
    """
    alert = []
    timers = list(timers)
    snapshot = cmdlines if isinstance(cmdlines, _ProcessSnapshot) else _snapshot_cmdlines(cmdlines)
    from swarph_cli.channel import read_channel_heartbeat

    for name, inbox in cells.items():
        rec = _cell_rec(state, name)
        # The cell's monitor owns DEAF alerts, including off-host cells.
        # A client policy rejection must not open the generic outage workflow.
        if (read_channel_heartbeat(Path(inbox).parent, now) or {}).get("status") == "DEAF":
            continue
        if (_watching(inbox, snapshot, cell=name, proc_root=proc_root)
                or _timer_watched(name, timers)
                or _cron_watched(name, crontab)):
            rec["missing_since"] = None
            rec["outage"] = False
            rec["alerted_at"] = None
            rec.pop("outage_row", None)
            rec.pop("mint_attempted_at", None)
            rec.pop("list_failures", None)
            rec.pop("peer_attempts", None)
            rec.pop("send_attempts", None)
            continue
        _state_float(rec, "mint_attempted_at", name)
        alerted_at, alerted_repaired = _read_clock(rec, "alerted_at", name)
        _reset_list_failures(rec, name)
        since, since_repaired = _read_clock(rec, "missing_since", name)
        if since is None:
            if rec.get("outage") and since_repaired:
                # The bad clock was cleared. Do not start a fresh gap; the
                # open outage is already due. Anchor missing_since just past
                # the gap so a later pass can still measure a realert.
                rec["missing_since"] = now - gap - 1.0
                alert.append(name)
                continue
            rec["missing_since"] = now
            continue
        if rec.get("outage") and alerted_repaired:
            alert.append(name)
            continue
        if now - since <= gap:
            continue
        if not rec.get("outage"):
            alert.append(name)
            continue
        if alerted_at is None:
            continue
        if now - alerted_at >= REALERT_SECONDS:
            alert.append(name)
    return alert


def _bearer(token_file: str, sender: str) -> str:
    path = (token_file or "").strip()
    if not path and sender:
        path = os.path.expanduser(f"~/.config/swarph/{sender}.peer_token")
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


_PEER_NAME = re.compile(r"[a-z][a-z0-9-]{0,62}[a-z0-9]")  # the gateway's PEER_NAME_RE
# The gateway still lists peers registered before that rule: a machine name, all capitals.
_LEGACY_PEER_NAME = re.compile(r"[A-Z][A-Z0-9-]{0,62}[A-Z0-9]")


class PeersUnreadable(Exception):
    """Card #2050: /peers gave no trustworthy membership; the pass is skipped."""


class ListingUnknown(Exception):
    """A timer or process listing hit its limit. The pass is skipped."""


def enabled_peer_names(gateway: str, token: str) -> set[str] | None:
    """Registered, enabled peer names; None only when no gateway is configured.

    None keeps the legacy local behaviour: every state directory is watched. With a
    gateway configured, anything inconclusive raises PeersUnreadable and the caller
    skips the pass (card #2050, bar agreed on the card, posts 124031 and DM 124034):
    a timeout or HTTP error, unreadable bytes, bad JSON or shape, a raw [], or any
    unusable row. A malformed listing is refused as a whole, never trimmed to its good
    rows. A valid non-empty listing whose peers are all disabled is a real answer and
    returns set().
    """
    if not gateway:
        return None
    req = urllib.request.Request(gateway.rstrip("/") + "/peers")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, http.client.HTTPException,
            OSError, TimeoutError, UnicodeDecodeError, ValueError) as exc:  # F7: IncompleteRead etc.
        raise PeersUnreadable(type(exc).__name__) from None
    rows = data if isinstance(data, list) else (
        data.get("peers") if isinstance(data, dict) else None)
    if not isinstance(rows, list) or len(rows) == 0:
        raise PeersUnreadable("no peer rows")
    seen: dict[str, bool] = {}
    for peer in rows:
        name = peer.get("name") if isinstance(peer, dict) else None
        if not isinstance(name, str) or not (
                _PEER_NAME.fullmatch(name) or _LEGACY_PEER_NAME.fullmatch(name)):
            raise PeersUnreadable("unusable peer row")  # F6: blank, padded or invalid names
        if "enabled" not in peer:
            enabled = True
        else:
            raw = peer["enabled"]
            if raw in (True, 1, "1", "true", "True") and not isinstance(raw, float):
                enabled = True
            elif raw in (False, 0, "0", "false", "False") and not isinstance(raw, float):
                enabled = False
            else:
                raise PeersUnreadable("unusable enabled value")  # F6: null, {} and the like
        if seen.setdefault(name, enabled) != enabled:
            raise PeersUnreadable("contradictory duplicate rows")  # F6
    return {name for name, enabled in seen.items() if enabled}


def retain_registered(cells: dict[str, str], state: dict,
                      names: set[str] | None) -> dict[str, str]:
    """Drop peers the gateway does not list, and disabled peers.

    State entries go too, so a defunct cell does not stay in the watchdog
    file after the pass that noticed it. None means the list was unreadable
    and the set is unchanged.
    """
    if names is None:
        return cells
    for name in list(state):
        if name not in names:
            state.pop(name, None)
    return {name: inbox for name, inbox in cells.items() if name in names}


def _board_line(proc: subprocess.CompletedProcess) -> str:
    text = proc.stdout if (proc.stdout or "").strip() else proc.stderr
    lines = (text or "").splitlines()
    return lines[0] if lines else ""


def _log_board(label: str, proc: subprocess.CompletedProcess) -> None:
    print(
        f"wake_watchdog: {label} rc={proc.returncode} {_board_line(proc)}",
        file=sys.stderr, flush=True)


_MARKER_BOUNDARY = r"[A-Za-z0-9_.-]"


def _has_dead_wake_marker(accept: object, sender: str) -> bool:
    if not isinstance(accept, str) or not sender:
        return False
    pattern = rf"(?<!{_MARKER_BOUNDARY})WAKE-DEAD {re.escape(sender)}(?!{_MARKER_BOUNDARY})"
    return re.search(pattern, accept) is not None


def _parse_iso_ts(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _row_from_this_outage(row: dict, rec: dict) -> bool:
    raw_missing = rec.get("missing_since")
    missing_since: float | None = None
    if isinstance(raw_missing, (int, float)) and not isinstance(raw_missing, bool):
        missing_since = float(raw_missing)
    elif isinstance(raw_missing, str):
        try:
            missing_since = float(raw_missing)
        except ValueError:
            missing_since = None
    created_ts = _parse_iso_ts(row.get("created_at"))
    if created_ts is not None and missing_since is not None:
        return created_ts >= missing_since
    mint_at = rec.get("mint_attempted_at")
    if mint_at is not None and not isinstance(mint_at, bool):
        try:
            mint_ts = float(mint_at)
        except (TypeError, ValueError):
            return False
        return True if missing_since is None else mint_ts >= missing_since
    return False


def _run_board(argv: list[str], label: str, *, log_ok: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = proc_limit.call(subprocess.run, 
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False, timeout=SUBPROCESS_TIMEOUT, role="loop", site="wake_watchdog.1037")
    except subprocess.TimeoutExpired:
        print(
            f"wake_watchdog: {label} timed out after {SUBPROCESS_TIMEOUT}s",
            file=sys.stderr, flush=True)
        return subprocess.CompletedProcess(argv, 124, stdout="", stderr="timed out")
    except OSError as exc:
        print(
            f"wake_watchdog: {label} failed: {exc}",
            file=sys.stderr, flush=True)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=str(exc))
    if log_ok or proc.returncode != 0:
        _log_board(label, proc)
    return proc


def _list_open_dead_wake_rows(swarph: str, sender: str, token_file: str) -> list[dict] | None:
    """List open commander-held dead-wake rows created by `sender` on card 729.

    Fails closed (logs reason to stderr and returns None) if the command cannot
    be executed, exits non-zero, or returns empty/invalid/unexpected JSON.
    """
    argv = [swarph, "board", "obligations", "list", "--card", "729",
            "--holder", "commander", "--status", "open", "--json",
            "--as", sender]
    if token_file:
        argv.extend(["--token-file", token_file])
    try:
        listed = proc_limit.call(subprocess.run, 
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False, timeout=SUBPROCESS_TIMEOUT, role="loop", site="wake_watchdog.1067")
    except subprocess.TimeoutExpired:
        print(
            f"wake_watchdog: obligations list timed out after {SUBPROCESS_TIMEOUT}s",
            file=sys.stderr, flush=True)
        return None
    except OSError as exc:
        print(f"wake_watchdog: obligations list failed: {exc}",
              file=sys.stderr, flush=True)
        return None
    _log_board("obligations list", listed)
    if listed.returncode != 0:
        print(f"wake_watchdog: obligations list failed with rc={listed.returncode}",
              file=sys.stderr, flush=True)
        return None
    raw = (listed.stdout or "").strip()
    if not raw:
        print("wake_watchdog: obligations list returned empty output",
              file=sys.stderr, flush=True)
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"wake_watchdog: obligations list returned invalid JSON: {exc}",
              file=sys.stderr, flush=True)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("obligations"), list):
        print("wake_watchdog: obligations list payload missing obligations list",
              file=sys.stderr, flush=True)
        return None
    matched: list[dict] = []
    for row in data["obligations"]:
        if not isinstance(row, dict):
            continue
        if str(row.get("card_id")) != "729":
            continue
        if row.get("holder") != "commander":
            continue
        if row.get("status") not in (None, "open"):
            continue
        if row.get("created_by") != sender:
            continue
        if not _has_dead_wake_marker(row.get("accept"), sender):
            continue
        if not row.get("id"):
            continue
        matched.append(row)
    return matched


def _parse_minted_row_id(text: str) -> int | None:
    """Return the minted obligation row id from the first non-empty line, or None."""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = re.match(r"^(?:minted\s+)?#(\d+)\b", stripped)
        return int(match.group(1)) if match else None
    return None


def _realert_note_argv(swarph: str, sender: str, token_file: str, oid, since: str) -> list[str]:
    """Build argv for a re-alert status note referencing an already-open row."""
    note = [swarph, "board", "cards", "say", "729",
            "--kind", "status", "--to", "commander",
            "--content", f"still open (row #{oid}): {commander_alert(sender, since)}",
            "--as", sender]
    if token_file:
        note.extend(["--token-file", token_file])
    return note


def _note_argv(swarph: str, sender: str, token_file: str, oid, when: str) -> list[str]:
    ids = list(oid) if isinstance(oid, (list, tuple)) else [oid]
    if len(ids) == 1:
        row_clause = f"dead-wake row #{ids[0]} can be dismissed"
    else:
        rows_text = ", ".join(f"#{i}" for i in ids)
        row_clause = f"dead-wake rows {rows_text} can be dismissed"
    note = [swarph, "board", "cards", "say", "729",
            "--kind", "status", "--to", "commander",
            "--content", f"{sender} DM wake recovered at {when}; {row_clause}",
            "--as", sender]
    if token_file:
        note.extend(["--token-file", token_file])
    return note


def _pick_oid(candidates: list[dict], recorded_row: object) -> object:
    if recorded_row is not None:
        for row in candidates:
            if str(row["id"]) == str(recorded_row):
                return row["id"]
    return candidates[0]["id"]


def _settle_self_mark(rec: dict, now: float, result: str,
                      state_path: Path, state: dict) -> bool:
    """Commit the realert clock unless this failure still has retries left."""
    if result == "retry":
        save_state(state_path, state)
        return False
    rec["outage"] = True
    rec["alerted_at"] = now
    save_state(state_path, state)
    return result in ("ok", "held")


def _handle_self_outage(swarph: str, sender: str, token_file: str,
                        inbox: str, now: float, state: dict,
                        state_path: Path) -> bool:
    """Idempotently record or re-alert a self-outage without minting duplicates.

    A lock file or state directory that cannot be opened is one skipped mint,
    not a dead pass. Peer alerts still run.
    """
    try:
        with _mint_lock(state_path):
            return _handle_self_outage_locked(
                swarph, sender, token_file, inbox, now, state, state_path)
    except PermissionError as exc:
        print(
            f"wake_watchdog: cannot take mint lock ({exc}); "
            "skipping self-outage mint this pass",
            file=sys.stderr, flush=True)
        return False


def _handle_self_outage_locked(swarph: str, sender: str, token_file: str,
                               inbox: str, now: float, state: dict,
                               state_path: Path) -> bool:
    """The self-outage body. Callers hold the mint lock."""
    rec = _cell_rec(state, sender)
    existing = _list_open_dead_wake_rows(swarph, sender, token_file)
    listing_failed = existing is None
    if existing is None:
        try:
            failures = int(rec.get("list_failures") or 0) + 1
        except (TypeError, ValueError):
            failures = 1
        rec["list_failures"] = failures
        if rec.get("outage"):
            save_state(state_path, state)
            print(
                f"wake_watchdog: not minting dead-wake row for {sender}: "
                f"outage already active and open-row listing failed ({failures})",
                file=sys.stderr, flush=True)
            return False
        if failures <= MAX_CONSECUTIVE_LIST_FAILURES:
            save_state(state_path, state)
            print(
                f"wake_watchdog: not minting dead-wake row for {sender}: "
                f"open-row listing failed ({failures}/{MAX_CONSECUTIVE_LIST_FAILURES})",
                file=sys.stderr, flush=True)
            return False
        slot = _attempt_slot(rec, "send_attempts", "mint")
        if _success_holds(slot, now) or _failure_capped(slot, now):
            held = _success_holds(slot, now)
            rec["outage"] = True
            rec["alerted_at"] = now
            save_state(state_path, state)
            print(
                f"wake_watchdog: open-row listing failed ({failures}) for {sender}; "
                "fallback mint already attempted, not minting again",
                file=sys.stderr, flush=True)
            return held
        print(
            f"wake_watchdog: open-row listing failed {failures} consecutive times "
            f"(cap={MAX_CONSECUTIVE_LIST_FAILURES}) for {sender}; "
            "minting once despite listing failure",
            file=sys.stderr, flush=True)
        existing = []
    else:
        rec["list_failures"] = 0

    if existing:
        if rec.get("outage"):
            oid = _pick_oid(existing, rec.get("outage_row"))
            rec["outage_row"] = oid
            slot = _attempt_slot(rec, "send_attempts", "realert")
            result = _dispatch_attempt(
                slot, now,
                lambda: _run_board(
                    _realert_note_argv(
                        swarph, sender, token_file, oid, _dead_since(inbox, rec)),
                    f"cards say {oid}").returncode == 0,
                state_path, state, hold_success=False)
            if result == "retry":
                return False
            rec["alerted_at"] = now
            save_state(state_path, state)
            return result in ("ok", "held")
        this_outage = [r for r in existing if _row_from_this_outage(r, rec)]
        if this_outage:
            oid = _pick_oid(this_outage, rec.get("outage_row"))
            print(
                f"wake_watchdog: dead-wake row #{oid} from this outage already open for {sender}; "
                "recording without minting",
                file=sys.stderr, flush=True)
            rec["outage_row"] = oid
            rec["outage"] = True
            rec["alerted_at"] = now
            save_state(state_path, state)
            return True
        oid = _pick_oid(existing, rec.get("outage_row"))
        open_keys = {str(r["id"]) for r in existing}
        if isinstance(rec.get("noted"), list):
            rec["noted"] = [x for x in rec["noted"] if str(x) not in open_keys]
        rec["outage_row"] = oid
        print(
            f"wake_watchdog: older open dead-wake row #{oid} found for {sender}; "
            "sending note and clearing recovery mark",
            file=sys.stderr, flush=True)
        slot = _attempt_slot(rec, "send_attempts", "realert")
        result = _dispatch_attempt(
            slot, now,
            lambda: _run_board(
                _realert_note_argv(
                    swarph, sender, token_file, oid, _dead_since(inbox, rec)),
                f"cards say {oid}").returncode == 0,
            state_path, state, hold_success=False)
        return _settle_self_mark(rec, now, result, state_path, state)

    content = commander_alert(sender, _dead_since(inbox, rec))
    ask_argv = [swarph, "board", "cards", "ask", "729",
                "--holder", "commander",
                "--accept", f"WAKE-DEAD {sender}",
                "--as", sender, content]
    if token_file:
        ask_argv.extend(["--token-file", token_file])
    rec["mint_attempted_at"] = now
    slot = _attempt_slot(rec, "send_attempts", "mint")
    asked: dict[str, subprocess.CompletedProcess] = {}

    def _ask() -> bool:
        asked["proc"] = _run_board(ask_argv, "cards ask 729")
        return asked["proc"].returncode == 0

    result = _dispatch_attempt(
        slot, now, _ask, state_path, state, hold_success=True)
    if result == "ok":
        minted_id = _parse_minted_row_id(asked["proc"].stdout or "")
        if minted_id is not None:
            rec["outage_row"] = minted_id
        rec["outage"] = True
        rec["alerted_at"] = now
        save_state(state_path, state)
        return True
    if result == "retry":
        # A non-zero exit can still have stored the row. Hold the mint slot
        # across the listing cap so that ask does not mint a second row.
        # An ask that failed without a row id stays a plain failure: the
        # listing-cap fallback is still allowed to mint once. A mint that
        # itself happened because the listing was already down is not held
        # here; that path keeps the three-attempt cap.
        if not listing_failed:
            proc = asked.get("proc")
            minted_id = _parse_minted_row_id(
                (proc.stdout if proc is not None else "") or "")
            if minted_id is not None:
                rec["outage_row"] = minted_id
                slot["ok"] = True
                save_state(state_path, state)
                print(
                    f"wake_watchdog: ask for {sender} stored row #{minted_id} "
                    "despite a non-zero exit; holding the mint slot",
                    file=sys.stderr, flush=True)
        return False
    rec["outage"] = True
    rec["alerted_at"] = now
    save_state(state_path, state)
    return result == "held"


def _release_recovered_commander_rows(swarph: str, sender: str, token_file: str,
                                      now: float, state: dict, state_path: Path) -> None:
    """Tell the commander this sender's dead-wake row can be dismissed.

    Under commander-for-life the row is taken at mint, so the cell token
    cannot close, withdraw, or amend it. One status note on card 729 names
    every open row. A non-zero exit is retried on later passes, up to
    MAX_SEND_ATTEMPTS, and then waits REALERT_SECONDS. A successful note is
    recorded in ``noted`` and is not sent again. A failed note is logged and
    the pass continues. An untaken row is still withdrawn. A taken row is
    logged once. Every board call's return code and first output line are logged.
    """
    matched = _list_open_dead_wake_rows(swarph, sender, token_file)
    if not matched:
        return
    when = _format_ts(now)
    rec = _cell_rec(state, sender)
    logged = rec.setdefault("logged_taken", [])
    if not isinstance(logged, list):
        logged = []
        rec["logged_taken"] = logged
    noted = rec.setdefault("noted", [])
    if not isinstance(noted, list):
        noted = []
        rec["noted"] = noted
    open_ids = []
    seen_ids: set[str] = set()
    for row in matched:
        oid = row.get("id")
        key = str(oid)
        if key not in seen_ids:
            seen_ids.add(key)
            open_ids.append(oid)
    noted_keys = {str(x) for x in noted}
    unnoted = [oid for oid in open_ids if str(oid) not in noted_keys]
    if unnoted:
        slot = _attempt_slot(rec, "recovery_attempts", "note")
        label = (f"cards say {open_ids[0]}" if len(open_ids) == 1
                 else f"cards say {len(open_ids)} rows")
        result = _dispatch_attempt(
            slot, now,
            lambda: _run_board(
                _note_argv(swarph, sender, token_file, open_ids, when),
                label).returncode == 0,
            state_path, state, hold_success=False)
        if result == "ok":
            for oid in open_ids:
                if str(oid) not in noted_keys:
                    noted.append(oid)
                    noted_keys.add(str(oid))
            save_state(state_path, state)
    logged_keys = {str(x) for x in logged}
    for row in matched:
        oid = row.get("id")
        if row.get("taken_at"):
            if str(oid) not in logged_keys:
                print(
                    f"wake_watchdog: taken {oid} left for the commander",
                    file=sys.stderr, flush=True)
                logged.append(oid)
                logged_keys.add(str(oid))
                save_state(state_path, state)
            continue
        withdraw = [swarph, "board", "obligations", "withdraw", str(oid),
                    "--reason", f"recovered {when}", "--as", sender]
        if token_file:
            withdraw.extend(["--token-file", token_file])
        _run_board(withdraw, f"obligations withdraw {oid}")


def cells_under(root: Path) -> dict[str, str]:
    found = {}
    if not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        inbox = child / "mesh-sidecar" / "inbox.log"
        if inbox.is_file():
            found[child.name] = str(inbox)
    return found


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _listing(argv: list[str]) -> str:
    """A missing binary is an empty listing, which is also a host with no timers."""
    try:
        listed = proc_limit.call(subprocess.run, 
            argv, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False,
            timeout=SUBPROCESS_TIMEOUT, role="loop", site="wake_watchdog.1440")
    except subprocess.TimeoutExpired as exc:
        raise ListingUnknown(argv[0] if argv else "listing") from exc
    except (FileNotFoundError, OSError):
        return ""
    return listed.stdout or ""


def _crontab() -> str:
    return _listing(["crontab", "-l"])


def _timer_lines() -> list[str]:
    return _listing(
        ["systemctl", "--user", "list-timers", "--all", "--no-legend"]).splitlines()


def _alert_supervisor(recorded: str | None) -> str:
    """A unit name recorded at start, or a cgroup blob from an older test.

    A plain unit name is trusted: the monitor wrote it from its own cgroup
    while the pid was still its own. Cgroup text is parsed the same way.
    """
    if not recorded or not str(recorded).strip():
        return "unsupervised"
    text = str(recorded).strip()
    if "/" in text or "\n" in text:
        return supervisor_from_cgroup(text)
    if text.startswith("user@"):
        return "unsupervised"
    return text


def recorded_supervisor(root: Path, cell: str) -> str | None:
    """The supervisor field of monitor.pid.

    The pid in that file may be dead, and a dead pid can be reused by an
    unrelated process. The field was written at start and still answers.
    This function does not open a process listing.
    """
    pidfile = root / cell / "mesh-sidecar" / "monitor.pid"
    try:
        rec = json.loads(pidfile.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    who = rec.get("supervisor")
    if isinstance(who, str) and who.strip():
        return who.strip()
    return None


def mesh_send(swarph: str, to: str, sender: str, content: str,
             token_file: str = "") -> int:
    """Send one FYI. A self-send is refused and logged. The token is a path."""
    if sender and to and sender == to:
        print(f"wake_watchdog: refusing self-send to {to}", file=sys.stderr)
        return 2
    argv = [swarph, "mesh", "send", to, "--as", sender, "--kind", "fyi",
            "--content", content]
    if token_file:
        argv.extend(["--token-file", token_file])
    try:
        proc = proc_limit.call(subprocess.run, argv, check=False, timeout=SUBPROCESS_TIMEOUT, role="loop", site="wake_watchdog.1505")
    except subprocess.TimeoutExpired:
        print(
            f"wake_watchdog: mesh send to {to} timed out after {SUBPROCESS_TIMEOUT}s",
            file=sys.stderr, flush=True)
        return 1
    except OSError as exc:
        print(
            f"wake_watchdog: mesh send to {to} failed: {exc}",
            file=sys.stderr, flush=True)
        return 1
    return proc.returncode


def _legacy_peer_holds(val: object, now: float) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return (now - float(val)) < REALERT_SECONDS


def _handle_peer_outage(swarph: str, name: str, sender: str, escalate: str,
                        token_file: str, now: float, state: dict,
                        state_path: Path) -> bool:
    rec = _cell_rec(state, name)
    attempts = rec.get("peer_attempts")
    if not isinstance(attempts, dict):
        if attempts is not None:
            _log_reset(name, "peer_attempts", attempts)
        attempts = {}
        rec["peer_attempts"] = attempts

    def run_channel(ch: str, send: Callable[[], bool]) -> str:
        val = attempts.get(ch)
        if isinstance(val, dict):
            return _dispatch_attempt(
                val, now, send, state_path, state, hold_success=True)
        if _legacy_peer_holds(val, now):
            return "held"
        slot: dict = {}
        attempts[ch] = slot
        return _dispatch_attempt(
            slot, now, send, state_path, state, hold_success=True)

    dm = run_channel(
        "dm",
        lambda: mesh_send(
            swarph, name, sender,
            "IMMUNE (cell watchdog): your DM wake is dead, re-arm",
            token_file) == 0)
    card_argv = [
        swarph, "board", "cards", "say", "729", "--as", sender,
        "--to", name,
        "--content", f"IMMUNE (cell watchdog) — {name}: DM wake is dead, re-arm",
    ]
    if token_file:
        card_argv.extend(["--token-file", token_file])
    card = run_channel(
        "card",
        lambda: _run_board(
            card_argv, f"cards say 729 ({name})", log_ok=False).returncode == 0)
    if not (escalate and escalate != name):
        esc = "ok"
    else:
        esc = run_channel(
            "escalate",
            lambda: mesh_send(
                swarph, escalate, sender,
                f"IMMUNE (cell watchdog) — {name}: DM wake is dead, re-arm",
                token_file) == 0)

    outcomes = (dm, card, esc)
    if any(item == "retry" for item in outcomes):
        return False
    rec["outage"] = True
    rec["alerted_at"] = now
    save_state(state_path, state)
    return all(item in ("ok", "held") for item in outcomes)


# -- card #1921: unread-age leg ------------------------------------------------
#
# A running monitor is not delivery. gpt-ops on 12-02: swarph-monitor@gpt-ops
# was up, its waker read a missing inbox.log, and #7680 sat 30 h unread while
# this watchdog credited the live monitor and never named the cell. This leg
# reads each cell's DM unread COUNT (GET /messages/unread-count, count only,
# never bodies) as the watchdog identity. A count that stays above 0 and does
# not decrease for more than UNREAD_STUCK_SECONDS is an outage of kind
# "reader alive, nothing consumed", whatever the process table says.
#
# Commander go 2026-12-03 09:12Z (card #1921 post 114356): on such an outage
# this unit may restart THAT cell's OWN wake units in user scope, once per
# outage, from an explicit allowlist file. Nothing else: no pane typing, no
# kill, no system unit, no unit outside the allowlist.

UNREAD_STUCK_SECONDS = 3 * 60 * 60
# After the one restart, the alert waits this long for the count to move.
UNREAD_RESTART_GRACE_SECONDS = 30 * 60
UNREAD_KIND = "reader alive, nothing consumed"

# Retired lanes (no-Cursor / no-Grok decisions): never alerted, on any leg.
RETIRED_LANES = ("copilot", "cursor-*", "grok-*")

RESTART_ALLOWLIST_ENV = "WAKE_WATCHDOG_RESTART_ALLOWLIST"
RESTART_ALLOWLIST_DEFAULT = "~/.config/swarph/wake-restart-allowlist.json"
_UNIT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._:-]*\.(service|timer)")
WAKE_UNIT_PREFIXES = ("swarph-monitor@", "swarph-monitor-", "swarph-monitor-go@",
                      "swarph-codex-waker@", "swarph-codex-outbox@")


def is_retired(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in RETIRED_LANES)


def drop_retired(cells: dict[str, str]) -> dict[str, str]:
    """Retired lanes leave every leg: no writer, outage or unread alert."""
    return {name: inbox for name, inbox in cells.items() if not is_retired(name)}


def unread_counts(gateway: str, cells: Iterable[str], token: str | None) -> dict[str, int | None]:
    """Count-only reads as the watchdog identity. None = unknown (no change)."""
    from swarph_cli.commands.watchdog import _gateway_unread_via_count
    if not gateway:
        return {name: None for name in cells}
    return {name: _gateway_unread_via_count(gateway, name, token) for name in cells}


def _unread_rec(state: dict, name: str) -> dict:
    rec = _cell_rec(state, name)
    u = rec.get("unread")
    if not isinstance(u, dict):
        if u is not None:
            _log_reset(name, "unread", u)
        u = {}
        rec["unread"] = u
    return u


def _num(u: dict, key: str, who: str) -> float | None:
    raw = u.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        _log_reset(who, f"unread.{key}", raw)
        u[key] = None
        return None
    return float(raw)


def _clear_unread(u: dict) -> None:
    for key in ("since", "outage", "restarted_at", "alerted_at", "alert_failures"):
        u.pop(key, None)


def unread_scan(counts: dict[str, int | None], state: dict, now: float, *,
                stuck: float = UNREAD_STUCK_SECONDS) -> list[str]:
    """Track each count; return the cells that are stuck on this pass.

    Stuck: the count has been > 0, and never lower than the pass before,
    for more than `stuck` seconds. A rise is not progress. A decrease or a
    0 ends the run (and any open outage). None (count unreadable) changes
    nothing: an unreadable gateway neither starts nor ends an outage.
    """
    out = []
    for name, n in counts.items():
        if n is None or isinstance(n, bool) or not isinstance(n, int):
            continue
        u = _unread_rec(state, name)
        prev = _num(u, "n", name)
        since = _num(u, "since", name)
        u["n"] = n
        if n <= 0:
            _clear_unread(u)
            continue
        if prev is None or prev <= 0 or n < prev or since is None:
            _clear_unread(u)
            u["since"] = now
            continue
        if now - since > stuck:
            out.append(name)
    return out


def load_restart_allowlist(path: Path) -> tuple[dict[str, list[str]], list[str]]:
    """{cell: [unit, ...]} and the reasons anything was refused.

    The file is a privilege grant, so it must be a regular file owned by
    this uid and not writable by group or other; otherwise NOTHING is
    allowed. Each unit must be a plain user unit name (no wildcard, no
    path), end in .service or .timer, and name its cell: a cell's OWN
    wake unit. Format: {"cells": {"gpt-ops": ["swarph-monitor@gpt-ops.service"]}}
    A cell with no accepted unit keeps an empty list: watched, never restarted.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {}, []
    except OSError as exc:
        return {}, [f"allowlist {path} unreadable: {exc}"]
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode):
        return {}, [f"allowlist {path} is not a regular file"]
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return {}, [f"allowlist {path} is not owned by this uid"]
    if st.st_mode & 0o022:
        return {}, [f"allowlist {path} is writable by group or other"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"allowlist {path} unparsable: {exc}"]
    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, dict):
        return {}, [f'allowlist {path} has no "cells" object']
    allowed: dict[str, list[str]] = {}
    refused: list[str] = []
    for cell, units in cells.items():
        # Keys are matched to cell names exactly (dict lookup), so a
        # pattern-looking key can never select a cell.
        if not isinstance(cell, str) or not isinstance(units, list):
            refused.append(f"allowlist entry {cell!r} refused")
            continue
        allowed[cell] = []
        for unit in units:
            if (not isinstance(unit, str) or not _UNIT_NAME.fullmatch(unit)
                    or not _names_cell(unit, cell)):
                refused.append(f"allowlist unit {unit!r} for {cell} refused "
                               f"(not a known wake-unit prefix plus the exact cell name)")
                continue
            # One restart per unit per outage: a repeated line is ignored,
            # first-seen order kept (#8059).
            if unit not in allowed[cell]:
                allowed[cell].append(unit)
    return allowed, refused


def _names_cell(unit: str, cell: str) -> bool:
    """True when the unit's name part (the name without its .service/.timer
    suffix) is a known wake-unit prefix plus exactly the cell name. So cell
    mistral cannot list swarph-monitor@mistral-probe.service (#8059), nor cell
    ops swarph-monitor@gpt-ops.service (post 114724)."""
    return unit.rsplit(".", 1)[0] in {prefix + cell for prefix in WAKE_UNIT_PREFIXES}


def _systemctl_user_restart(unit: str) -> bool:
    """The ONLY process this leg starts: systemctl --user restart <unit>."""
    try:
        proc = proc_limit.call(subprocess.run, ["systemctl", "--user", "restart", unit],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", check=False, timeout=SUBPROCESS_TIMEOUT, role="loop", site="wake_watchdog.1750")
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"wake_watchdog: restart {unit} failed: {exc}", file=sys.stderr, flush=True)
        return False
    if proc.returncode != 0:
        print(f"wake_watchdog: restart {unit} rc={proc.returncode}", file=sys.stderr, flush=True)
    return proc.returncode == 0


def handle_unread_outage(name: str, state: dict, now: float, allowlist: dict[str, list[str]], *,
                         dry_run: bool, alert: Callable[[str], bool],
                         restart: Callable[[str], bool] = _systemctl_user_restart) -> str:
    """One stuck cell on this pass. Returns restart, would-restart, grace,
    alert, alert-failed or held.

    First stuck pass of an outage: if the allowlist names units for this
    cell, restart each once (dry run only prints) and wait
    UNREAD_RESTART_GRACE_SECONDS. Still stuck after that, or no units
    listed: alert, then again every REALERT_SECONDS. The restart is never
    repeated inside one outage; a decrease or a 0 ends the outage.
    """
    u = _unread_rec(state, name)
    units = allowlist.get(name, [])
    restarted_at = _num(u, "restarted_at", name)
    if not u.get("outage"):
        if units and restarted_at is None:
            for unit in units:
                print(f"unread-stuck {name}: {'would restart' if dry_run else 'restart'}: "
                      f"systemctl --user restart {unit}", flush=True)
            if dry_run:
                return "would-restart"
            u["restarted_at"] = now
            for unit in units:
                restart(unit)
            return "restart"
        if restarted_at is not None and now - restarted_at < UNREAD_RESTART_GRACE_SECONDS:
            return "grace"
    alerted_at = _num(u, "alerted_at", name)
    if u.get("outage") and alerted_at is not None and now - alerted_at < REALERT_SECONDS:
        return "held"
    if dry_run:
        print(f"unread-stuck {name}: would alert ({UNREAD_KIND})", flush=True)
        return "alert"
    ok = alert(name)
    if ok:
        u["outage"] = True
        u["alerted_at"] = now
        return "alert"
    return "alert-failed"


def unread_alert_text(name: str, u: dict) -> str:
    since = u.get("since")
    when = _format_ts(float(since)) if isinstance(since, (int, float)) and not isinstance(since, bool) else "?"
    restarted = " after one allowlisted wake-unit restart" if u.get("restarted_at") is not None else ""
    return (f"IMMUNE (cell watchdog) — {name}: {UNREAD_KIND}: {u.get('n')} DM(s) unread "
            f"and not decreasing since {when}{restarted}")


def _unread_leg(cells: dict[str, str], state: dict, state_path: Path, now: float, *,
                names: set[str] | None, swarph: str, sender: str, escalate: str,
                token_file: str, dry_run: bool) -> None:
    """Card #1921: count reads, stuck detection, the one allowlisted restart,
    then the alert. Runs on every pass, dry run included (which prints the
    restart and the alert it would do and changes neither)."""
    allow_path = Path(os.path.expanduser(
        os.environ.get(RESTART_ALLOWLIST_ENV, "").strip() or RESTART_ALLOWLIST_DEFAULT))
    allowlist, refused = load_restart_allowlist(allow_path)
    for reason in refused:
        print(f"wake_watchdog: {reason}", file=sys.stderr, flush=True)
    # A cell that runs as its own Unix user has no directory under our state root.
    # The allowlist file names it; only this leg needs no local inbox.
    cells = drop_retired(retain_registered(
        {**dict.fromkeys(allowlist, ""), **cells}, state, names))
    from swarph_cli.commands.watchdog import _read_service_token
    token = _read_service_token() or _bearer(token_file, sender) or None
    counts = unread_counts(os.environ.get("MESH_GATEWAY_URL", "").strip(), cells, token)
    stuck = unread_scan(counts, state, now)
    save_state(state_path, state)

    def send_alert(name: str) -> bool:
        if not sender:
            return False
        text = unread_alert_text(name, _unread_rec(state, name))
        ok, channels = True, 0
        if name != sender:
            channels += 1
            # Not for the stuck cell itself to read: the board post is the record.
            argv = [swarph, "board", "cards", "say", "729", "--as", sender,
                    "--to", name, "--content", text]
            if token_file:
                argv.extend(["--token-file", token_file])
            ok = _run_board(argv, f"cards say 729 unread ({name})", log_ok=False).returncode == 0
        if escalate and escalate != sender:
            channels += 1
            ok = mesh_send(swarph, escalate, sender, text, token_file) == 0 and ok
        if not channels:
            print(f"wake_watchdog: unread outage of {name} (this unit's own identity) has no "
                  f"escalation peer to tell; not marked alerted", file=sys.stderr, flush=True)
            return False
        return ok

    for name in stuck:
        result = handle_unread_outage(name, state, now, allowlist,
                                      dry_run=dry_run, alert=send_alert)
        u = _unread_rec(state, name)
        if result == "alert-failed":
            fails = int(_num(u, "alert_failures", name) or 0) + 1
            u["alert_failures"] = fails
            if fails >= MAX_SEND_ATTEMPTS:
                # Back off like the other legs: wait out REALERT_SECONDS.
                u["outage"] = True
                u["alerted_at"] = now
                u["alert_failures"] = 0
        elif result == "alert":
            u.pop("alert_failures", None)
        print(f"unread-outage {name} n={u.get('n')}: {result}", flush=True)
        save_state(state_path, state)


def _swarph_bin() -> str:
    explicit = os.environ.get("SWARPH_BIN", "")
    if explicit:
        return explicit
    home = os.path.expanduser("~/.local/bin/swarph")
    if os.path.isfile(home):
        return home
    return "swarph"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="wake_watchdog")
    p.add_argument("--dry-run", action="store_true",
                   help="write state and list unwatched cells; do not send")
    p.add_argument("--as", dest="sender", default="",
                   help="cell the alert is sent as; the unit sets this")
    from swarph_cli import escalation
    p.add_argument("--escalate",
                   default=os.environ.get("WAKE_WATCHDOG_ESCALATE",
                                          escalation.alternate() or ""),
                   help="awake peer who also gets the outage DM (default: "
                        "$WAKE_WATCHDOG_ESCALATE, else $SWARPH_ESCALATION_ALTERNATE or "
                        "operator.json \"escalation_alternate\"; with none, no escalation)")
    p.add_argument("--token-file", default="",
                   help="bearer token file for the service identity; the path is passed through, never the value")
    args = p.parse_args(argv)
    root = Path(os.environ.get("SWARPH_STATE_ROOT", os.path.expanduser("~/swarph_state")))
    state_path = Path(os.environ.get(
        "WAKE_WATCHDOG_STATE",
        os.path.expanduser("~/.local/state/wake-watchdog.json")))
    import time
    proc_root = _resolve_proc_root(None)
    try:
        snapshot = _snapshot_cmdlines(_process_cmdlines(proc_root))
        timers = _timer_lines()
        crontab = _crontab()
    except ListingUnknown:
        # Same shape as peers unreadable: no scan and no state write. A missing
        # binary stays an empty listing; only a limit skips the pass.
        print("wake_watchdog: listing unreadable; pass skipped", flush=True)
        return 0
    cells = cells_under(root)
    state = load_state(state_path)
    now = _clock()
    token_file = (args.token_file or "").strip()
    sender = args.sender.strip()
    try:
        names = enabled_peer_names(
            os.environ.get("MESH_GATEWAY_URL", "").strip(),
            _bearer(token_file, sender))
    except PeersUnreadable:
        # Card #2050: no trustworthy membership, so no scan, prune, write or send this
        # pass. An alert needs the gateway anyway; the next scheduled pass runs normally.
        print("wake_watchdog: peers unreadable; pass skipped", flush=True)
        return 0
    cells = retain_registered(cells, state, names)
    # Card #1921: retired lanes leave every leg below.
    cells = drop_retired(cells)
    alert = scan(cells, snapshot, state, now, timers=timers, crontab=crontab, proc_root=proc_root)
    sender = args.sender.strip()
    escalate = (args.escalate or "").strip()
    if not escalate:
        escalation.say_none("wake_watchdog", "escalation peer",
                            escalation.ENV_ALTERNATE, escalation.KEY_ALTERNATE)
    if not args.dry_run and escalate and sender and escalate == sender:
        print("wake_watchdog: escalation peer equals the sender; refusing to send",
              file=sys.stderr)
        return 2
    swarph = _swarph_bin()

    def _status(name: str, _sw: str = swarph) -> int:
        try:
            proc = proc_limit.call(subprocess.run, 
                [_sw, "monitor", "status", "--as", name],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                check=False, timeout=SUBPROCESS_TIMEOUT, role="loop", site="wake_watchdog.1938")
        except (subprocess.TimeoutExpired, OSError):
            return 1
        return proc.returncode

    reported = enforce_writers(cells, status=_status, state=state)
    save_state(state_path, state)
    token_file = (args.token_file or "").strip()
    for name in reported:
        print(f"writer-down {name}", flush=True)
        if args.dry_run or not sender or not escalate:
            continue
        owned = bool(state.get(name, {}).get("systemd_owned"))
        sent = mesh_send(
            swarph, escalate, sender,
            writer_alert(name, recorded_supervisor(root, name), owned=owned),
            "")
        if sent == 0:
            state.setdefault(name, {})["writer_down"] = True
            save_state(state_path, state)
    _unread_leg(cells, state, state_path, now, names=names, swarph=swarph, sender=sender,
                escalate=escalate, token_file=token_file, dry_run=args.dry_run)
    if args.dry_run:
        for name, inbox in cells.items():
            if not (_watching(inbox, snapshot, cell=name, proc_root=proc_root)
                    or _timer_watched(name, timers)
                    or _cron_watched(name, crontab)):
                print(name, flush=True)
        return 0
    sender = args.sender.strip()
    if not sender:
        print("wake_watchdog: --as is empty; not marking any cell alerted", file=sys.stderr)
        return 2
    swarph = _swarph_bin()
    rc = 0
    if (sender in cells
            and _watching(cells[sender], snapshot, cell=sender, proc_root=proc_root)):
        _release_recovered_commander_rows(
            swarph, sender, token_file, now, state, state_path)
    for name in alert:
        print(f"outage {name}", flush=True)
        # Card #1256: the dead cell is this unit's own --as identity. A DM
        # to it, a card post addressed to it, and an escalate to a peer who
        # cannot respawn it all miss the commander. One commander-held row
        # on card 729 shows in the You tab and does not need the cell's wake.
        if name == sender:
            if not _handle_self_outage(
                    swarph, sender, token_file, cells[name], now, state, state_path):
                rc = 1
            continue
        if not _handle_peer_outage(
                swarph, name, sender, escalate, token_file, now, state, state_path):
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
