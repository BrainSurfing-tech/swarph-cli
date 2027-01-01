"""Card #1698 Part 1: login-refusal and silent-session alarms for the monitor.

Stdlib-only, fail-safe, zero credential reads, zero raw log/session text copied
into alerts/logs/ledgers. All alerts go through ``stall_alert.send_stall_alert_routed``
and all closes go through ``stall_alert.clear_stall_alert``.
"""
from __future__ import annotations

import json, math, os, re, stat, time, urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from swarph_cli import escalation, stall_alert

TAIL_MAX_BYTES = 256 * 1024
SILENT_SESSION_S = 30 * 60.0
REFUSAL_THRESHOLD = 2
GROK_REFUSAL_THRESHOLD = 1
_MAX_TS = 4102444800.0  # 2100-01-01T00:00:00Z
OPERATOR_CONFIG_PATH_TEXT = "~/.config/swarph/operator.json"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CLAUDE_LOGIN_PREFIXES = ("Login expired", "Anthropic profile login expired")
_CODEX_REFUSAL_PREFIX = "Your access token could not be refreshed"
_GROK_NEEDLES = ('"auth.permanent_failure.set"', '"shell.handle_prompt.done"')
_LOGIN_NOTE_PREFIX = "the login is refused"
_SILENT_NOTE_PREFIX = "messages go to a session that gives no sign"
_ACCEPT_NOTE_RE = re.compile(
    r"^(?:the login is refused|messages go to a session that gives no sign)(?: since (?:\d{2}:\d{2}Z|unknown))?$"
)


def escalation_gap_warning(self_name: str) -> str | None:
    """Point 1: read-only one-line warning when no other cell is told on alert."""
    target, alternate = escalation.target(), escalation.alternate()
    holder = (alternate or self_name) if self_name == target else self_name
    resp = stall_alert._responsible_from_yaml(self_name)
    esc = resp if (resp and resp not in (holder, self_name)) else (
        target if (target and target not in (holder, self_name)) else None
    )
    if holder != self_name or esc is not None:
        return None
    key = escalation.KEY_ALTERNATE if target == self_name else escalation.KEY_TARGET
    return f"warning: no other cell would be told on alert; set {key} in {OPERATOR_CONFIG_PATH_TEXT}"


def _fmt_hhmmz(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%MZ")
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _fmt_note(prefix: str, since_ts: float | None) -> str:
    hhmm = _fmt_hhmmz(since_ts) if since_ts is not None else "unknown"
    return f"{prefix} since {hhmm}" if hhmm != "unknown" else prefix


def format_login_refused_note(since_ts: float | None) -> str:
    return _fmt_note(_LOGIN_NOTE_PREFIX, since_ts)


def format_silent_session_note(since_ts: float) -> str:
    return _fmt_note(_SILENT_NOTE_PREFIX, since_ts)


def _parse_ts(value: Any) -> float | None:
    """Parse ISO-8601 strings or bounded epoch seconds/ms in [0, 4102444800]."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            fval = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(fval):
            return None
        if fval > 1e12:
            fval /= 1000.0
        return fval if 0.0 <= fval <= _MAX_TS else None
    if not isinstance(value, str) or not (s := value.strip()):
        return None
    s = (s[:-1] + "+00:00") if s.endswith("Z") else s
    s = re.sub(r"\.([0-9]+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
    try:
        dt = datetime.fromisoformat(s)
        ts = (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).timestamp()
        return ts if 0.0 <= ts <= _MAX_TS else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _is_safe_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value)) and ".." not in value


def _no_symlinks_under(path: Path, root: Path | None = None) -> bool:
    try:
        if root is None:
            return not path.is_symlink()
        cur = root
        if cur.is_symlink():
            return False
        for part in path.relative_to(root).parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return True
    except (OSError, ValueError):
        return False


def _open_regular_nofollow(path: Path, root: Path | None = None):
    if not _no_symlinks_under(path, root):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            return os.fdopen(fd, "rb")
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass
    return None


def _stat_regular(path: Path | None, root: Path | None = None) -> tuple[int, float] | None:
    if path is None or not _no_symlinks_under(path, root):
        return None
    try:
        st = os.lstat(path)
        return (st.st_size, st.st_mtime) if stat.S_ISREG(st.st_mode) else None
    except OSError:
        return None


def _stat_regular_size(path: Path | None, root: Path | None = None) -> int | None:
    info = _stat_regular(path, root)
    return info[0] if info is not None else None


def _read_tail_lines(
    path: Path, max_bytes: int = TAIL_MAX_BYTES, *, root: Path | None = None
) -> list[str] | None:
    """Return complete newline-terminated UTF-8 lines, or None if unreadable."""
    if max_bytes <= 0:
        return []
    fh = _open_regular_nofollow(path, root=root)
    if fh is None:
        return None
    try:
        with fh:
            fh.seek(0, os.SEEK_END)
            start = max(0, fh.tell() - max_bytes)
            fh.seek(start, os.SEEK_SET)
            raw = fh.read(max_bytes)
    except OSError:
        return None
    if not raw:
        return []
    if start > 0:
        nl = raw.find(b"\n")
        if nl == -1:
            return []
        raw = raw[nl + 1:]
    last_nl = raw.rfind(b"\n")
    if last_nl == -1:
        return []
    lines: list[str] = []
    for chunk in raw[:last_nl].split(b"\n"):
        if chunk:
            try:
                text = chunk.decode("utf-8").rstrip("\r")
                if text:
                    lines.append(text)
            except UnicodeDecodeError:
                continue
    return lines


@dataclass
class ScanResult:
    refusal_count: int = 0
    consecutive_refusals: int = 0
    threshold_crossings: int = 0
    active: bool = False
    first_refusal_ts: float | None = None
    last_event_kind: str | None = None
    last_event_ts: float | None = None
    readable: bool = True
    events_seen: int = 0
    threshold: int = REFUSAL_THRESHOLD


def _record(res: ScanResult, kind: str, ts: float | None) -> None:
    res.events_seen += 1
    if kind == "refusal":
        res.refusal_count += 1
        if res.consecutive_refusals == 0:
            res.first_refusal_ts = ts
        res.consecutive_refusals += 1
        if res.consecutive_refusals == res.threshold:
            res.threshold_crossings += 1
    else:
        res.consecutive_refusals, res.first_refusal_ts = 0, None
    res.last_event_kind, res.last_event_ts = kind, ts


def _scan(path: Path, max_bytes: int, root: Path | None, threshold: int, needles: tuple[str, ...], handle: Callable[[dict, ScanResult], None]) -> ScanResult:
    res = ScanResult(threshold=threshold)
    lines = _read_tail_lines(path, max_bytes=max_bytes, root=root)
    if lines is None:
        res.readable = False
        return res
    for line in lines:
        if needles and not any(n in line for n in needles):
            continue
        try:
            obj = json.loads(line)
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(obj, dict):
            handle(obj, res)
    res.active = res.consecutive_refusals >= res.threshold
    return res


def scan_claude_session(path: Path, max_bytes: int = TAIL_MAX_BYTES, *, root: Path | None = None) -> ScanResult:
    def _h(obj: dict, res: ScanResult) -> None:
        if obj.get("type") != "assistant":
            return
        ts = _parse_ts(obj.get("timestamp"))
        msg = obj.get("message")
        if obj.get("isApiErrorMessage") is True:
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list) and any(
                isinstance(b, dict) and isinstance(b.get("text"), str) and b["text"].startswith(_CLAUDE_LOGIN_PREFIXES)
                for b in content
            ):
                _record(res, "refusal", ts)
        elif not obj.get("error") and not (isinstance(msg, dict) and msg.get("model") == "<synthetic>"):
            _record(res, "good", ts)
    return _scan(path, max_bytes, root, REFUSAL_THRESHOLD, (), _h)


def scan_codex_session(path: Path, max_bytes: int = TAIL_MAX_BYTES, *, root: Path | None = None) -> ScanResult:
    def _h(obj: dict, res: ScanResult) -> None:
        payload = obj.get("payload")
        if obj.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "task_complete":
            return
        ts = _parse_ts(obj.get("timestamp")) or _parse_ts(payload.get("timestamp")) or _parse_ts(obj.get("ts"))
        err = payload.get("error")
        if err is None:
            _record(res, "good", ts)
        elif isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].startswith(_CODEX_REFUSAL_PREFIX):
            _record(res, "refusal", ts)
    return _scan(path, max_bytes, root, REFUSAL_THRESHOLD, ('"task_complete"',), _h)


def scan_grok_log(path: Path, max_bytes: int = TAIL_MAX_BYTES, *, root: Path | None = None) -> ScanResult:
    """Pre-filters BEFORE json.loads so preceding oidc error lines are never parsed."""
    def _h(obj: dict, res: ScanResult) -> None:
        msg = obj.get("msg")
        ts = _parse_ts(obj.get("ts")) or _parse_ts(obj.get("time")) or _parse_ts(obj.get("timestamp"))
        if msg == "auth.permanent_failure.set":
            ctx = obj.get("ctx")
            if isinstance(ctx, dict) and ctx.get("reason") == "RefreshTokenRejected":
                _record(res, "refusal", ts)
        elif msg == "shell.handle_prompt.done":
            _record(res, "good", ts)
    return _scan(path, max_bytes, root, GROK_REFUSAL_THRESHOLD, _GROK_NEEDLES, _h)


def _scandir_dirs(parent: Path, name_len: int | None = None):
    try:
        with os.scandir(parent) as it:
            for e in it:
                try:
                    if (name_len is None or (len(e.name) == name_len and e.name.isdigit())) and e.is_dir(follow_symlinks=False):
                        yield Path(e.path)
                except OSError:
                    continue
    except OSError:
        return


def _dated_dirs(root: Path):
    try:
        if root.is_symlink() or not root.is_dir():
            return
    except OSError:
        return
    for y in _scandir_dirs(root, 4):
        for m in _scandir_dirs(y, 2):
            yield from _scandir_dirs(m, 2)


def _consider_regular(cand: Path, root: Path, best: tuple[float, Path | None]) -> tuple[float, Path | None]:
    if not _no_symlinks_under(cand, root):
        return best
    try:
        st = os.lstat(cand)
        return (st.st_mtime, cand) if stat.S_ISREG(st.st_mode) and st.st_mtime >= best[0] else best
    except OSError:
        return best


def codex_session_path(thread_id: str, home: Path | None = None) -> Path | None:
    if not _is_safe_id(thread_id):
        return None
    root, suffix, best = (home or Path.home()) / ".codex" / "sessions", f"-{thread_id}.jsonl", (-1.0, None)
    for dd in _dated_dirs(root):
        try:
            with os.scandir(dd) as it:
                for e in it:
                    try:
                        if e.name.startswith("rollout-") and e.name.endswith(suffix) and e.is_file(follow_symlinks=False):
                            best = _consider_regular(Path(e.path), root, best)
                    except OSError:
                        continue
        except OSError:
            continue
    return best[1]


def claude_session_path(session_id: str, home: Path | None = None) -> Path | None:
    if not _is_safe_id(session_id):
        return None
    root, fname, best = (home or Path.home()) / ".claude" / "projects", f"{session_id}.jsonl", (-1.0, None)
    try:
        if root.is_symlink() or not root.is_dir():
            return None
    except OSError:
        return None
    for proj in _scandir_dirs(root):
        best = _consider_regular(proj / fname, root, best)
    return best[1]


def grok_log_path(grok_home: str | Path | None = None, home: Path | None = None) -> Path:
    return (Path(grok_home) if grok_home else (home or Path.home()) / ".grok") / "logs" / "unified.jsonl"


def muse_session_path(session_id: str, home: Path | None = None) -> Path | None:
    if not _is_safe_id(session_id):
        return None
    root, best = (home or Path.home()) / ".local" / "share" / "muse" / "sessions", (-1.0, None)
    for dd in _dated_dirs(root):
        best = _consider_regular(dd / session_id / "session.jsonl", root, best)
    return best[1]


def _is_grok_sink(s: Any) -> bool:
    return (getattr(s, "name", "") or "").startswith("grok-leader:") or type(s).__name__ == "GrokLeaderSink"


def _is_codex_sink(s: Any) -> bool:
    return (getattr(s, "name", "") or "").startswith("codex:") and getattr(s, "thread", None) is not None


def _is_muse_sink(s: Any) -> bool:
    return not _is_grok_sink(s) and (getattr(s, "name", "") or "").startswith("muse:") and getattr(s, "session", None) is not None


def _codex_tid(sink: Any, self_name: str) -> str | None:
    t = getattr(sink, "thread", None)
    if not isinstance(t, str) or t != "@pin":
        return t if isinstance(t, str) else None
    try:
        from swarph_cli import codex_pin
        return codex_pin.resolve(self_name)
    except (OSError, ValueError):
        return None


def _alarm_state(state: Any) -> dict[str, Any]:
    st = getattr(state, "_login_alarm", None)
    if not isinstance(st, dict):
        st = {
            "path_cache": {},
            "p3_cache": {},
            "alert_open": False,
            "alert_kind": "",
            "alert_note": "",
            "close_pending": False,
            "hydrated": False,
            "skipped_login": False,
            "skipped_silent": False,
            "silent": {},
        }
        state._login_alarm = st
    return st


def _hydrate_open_row(state: Any, st: dict[str, Any]) -> None:
    if st.get("hydrated"):
        return
    if st.get("alert_open"):
        st["hydrated"] = True
        return
    gateway, token, self_name = (
        getattr(state, "gateway", None),
        getattr(state, "token", None),
        getattr(state, "self_name", None),
    )
    if not gateway or not token or not self_name:
        st["hydrated"] = True
        return
    try:
        rows = stall_alert._live(str(gateway).rstrip("/"), str(token), str(self_name))
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return
    st["hydrated"] = True
    for row in rows:
        head = str(row.get("accept") or "").split(" | ", 1)[0]
        if "; " not in head:
            continue
        note = head.split("; ", 1)[1].strip()
        if not _ACCEPT_NOTE_RE.fullmatch(note):
            continue
        if note.startswith(_LOGIN_NOTE_PREFIX):
            st["alert_open"], st["alert_kind"], st["alert_note"], st["close_pending"] = True, "login", note, False
            return
        if note.startswith(_SILENT_NOTE_PREFIX):
            st["alert_open"], st["alert_kind"], st["alert_note"], st["close_pending"] = True, "silent", note, False
            return


def _p2_spec(state: Any) -> tuple[tuple[str, str | None], str | None, str | None]:
    self_name, scoped = getattr(state, "self_name", "") or "", False
    for sink in getattr(state, "sinks", None) or ():
        if _is_codex_sink(sink):
            tid = _codex_tid(sink, self_name)
            return (("sink_codex", tid), "codex" if tid else None, tid)
        if _is_grok_sink(sink):
            gr = str(Path(sink.grok_home) if getattr(sink, "grok_home", None) else Path.home() / ".grok")
            return (("sink_grok", gr), "grok", gr)
        scoped = scoped or _is_muse_sink(sink)
    if scoped or not self_name:
        return (("none", None), None, None)
    try:
        from swarph_cli import cell
        c = cell.load_cell(cell.resolve_cell_path(self_name))
    except Exception:  # noqa: BLE001 - cell YAML is optional
        return (("none", None), None, None)
    if c.provider in ("codex", "claude"):
        sid = c.session_id
        if not sid and c.provider == "codex":
            try:
                from swarph_cli import codex_pin
                sid = codex_pin.resolve(self_name)
            except (OSError, ValueError):
                pass
        if not sid:
            try:
                sid, _ = cell._read_session_sidecar(cell.session_state_path(self_name))
            except Exception:  # noqa: BLE001
                sid = None
        return ((f"cell_{c.provider}", sid), c.provider if sid else None, sid)
    if c.provider == "grok":
        cg = c.cwd / ".grok-cell" / ".grok" if getattr(c, "cwd", None) else None
        try:
            gr = str(cg if (cg and (cg.is_symlink() or cg.is_dir())) else Path.home() / ".grok")
        except OSError:
            gr = str(Path.home() / ".grok")
        return (("cell_grok", gr), "grok", gr)
    return (("none", None), None, None)


def _resolve_path_cached(st: dict[str, Any], harness: str, target: str) -> tuple[Path, Path] | None:
    cache = st.setdefault("path_cache", {})
    key = (harness, target)
    cached = cache.get(key)
    if cached is not None and _stat_regular_size(cached[0], cached[1]) is not None:
        return cached
    if harness == "codex":
        root, path = Path.home() / ".codex" / "sessions", codex_session_path(target)
    elif harness == "claude":
        root, path = Path.home() / ".claude" / "projects", claude_session_path(target)
    elif harness == "muse":
        root, path = Path.home() / ".local" / "share" / "muse" / "sessions", muse_session_path(target)
    else:
        root = Path(target)
        cand = root / "logs" / "unified.jsonl"
        path = cand if _stat_regular_size(cand, root) is not None else None
    if path is None:
        cache.pop(key, None)
        return None
    cache[key] = (path, root)
    return (path, root)


def _resolve_p2_cached(state: Any, st: dict[str, Any]) -> tuple[str, Path, Path] | None:
    _key, harness, target = _p2_spec(state)
    if harness is None or target is None:
        return None
    found = _resolve_path_cached(st, harness, target)
    return (harness, found[0], found[1]) if found is not None else None


def resolve_point2_source(state: Any) -> tuple[str, Path] | None:
    res = _resolve_p2_cached(state, _alarm_state(state))
    return (res[0], res[1]) if res is not None else None


def _resolve_p3_cached(state: Any, st: dict[str, Any]) -> list[tuple[Any, Path, Path]]:
    self_name, p3_cache, out = getattr(state, "self_name", "") or "", st.setdefault("p3_cache", {}), []
    for sink in getattr(state, "sinks", None) or ():
        if _is_codex_sink(sink) and (tid := _codex_tid(sink, self_name)):
            harness, target = "codex", tid
        elif _is_muse_sink(sink):
            harness, target = "muse", sink.session
        else:
            continue
        found = _resolve_path_cached(st, harness, target)
        if found is not None:
            p3_cache[sink.name] = ((harness, target), found[0], found[1])
            out.append((sink, found[0], found[1]))
    return out


def resolve_point3_sinks(state: Any) -> list[tuple[Any, Path]]:
    return [(s, p) for s, p, _r in _resolve_p3_cached(state, _alarm_state(state))]


def has_alarm_source(state: Any) -> bool:
    return resolve_point2_source(state) is not None or bool(resolve_point3_sinks(state))


_SCANNERS = {"claude": scan_claude_session, "codex": scan_codex_session, "grok": scan_grok_log}


def active_stall_note(state: Any, sink: Any = None, now: float | None = None) -> str:
    st = getattr(state, "_login_alarm", None)
    if not isinstance(st, dict):
        return ""
    if st.get("alert_open") and not st.get("close_pending") and st.get("alert_note"):
        return str(st["alert_note"])
    name = getattr(sink, "name", None) if sink is not None else None
    entry = st.get("silent", {}).get(name) if name else None
    cached = st.get("p3_cache", {}).get(name) if name else None
    if not isinstance(entry, dict) or entry.get("anchor") is None or not cached:
        return ""
    if (float(time.time() if now is None else now) - float(entry["anchor"])) < SILENT_SESSION_S:
        return ""
    size = _stat_regular_size(cached[1], cached[2])
    return format_silent_session_note(float(entry["anchor"])) if (size is not None and size <= entry["size"]) else ""


def mark_note_sent(state: Any, sink: Any, note: str) -> None:
    if note and note.startswith(_SILENT_NOTE_PREFIX):
        st = _alarm_state(state)
        st["alert_open"], st["alert_kind"], st["alert_note"], st["close_pending"] = True, "silent", note, False
        st["skipped_silent"] = False


def check_monitor_alarms(
    state: Any,
    *,
    now: float | None = None,
    unread: int | None = None,
    get_unread: Callable[[], int | None] | None = None,
    already_cleared: bool = False,
) -> None:
    """Evaluate Point 2 (login refusals) and Point 3 (silent fixed sessions)."""
    cur_now, st, cleared = float(time.time() if now is None else now), _alarm_state(state), already_cleared
    per_sink: dict[str, dict[str, Any]] = st.setdefault("silent", {})
    p2, p3_sinks = _resolve_p2_cached(state, st), _resolve_p3_cached(state, st)
    if not st.get("hydrated") and (p2 is not None or p3_sinks):
        _hydrate_open_row(state, st)
    if already_cleared and st.get("alert_open"):
        st["alert_open"], st["alert_kind"], st["alert_note"], st["close_pending"] = False, "", "", False

    def _close_open() -> bool:
        nonlocal cleared
        if not cleared:
            if not stall_alert.clear_stall_alert(state.gateway, state.token, state.self_name):
                st["close_pending"] = True
                return False
            cleared = True
        st["alert_open"], st["alert_kind"], st["alert_note"], st["close_pending"] = False, "", "", False
        return True

    def _ensure_unread() -> int | None:
        nonlocal unread
        if unread is None and get_unread is not None:
            unread = get_unread()
        return unread

    def _open_routed(kind: str, count: int, pending: int, note: str) -> None:
        res = stall_alert.send_stall_alert_routed(state.gateway, state.token, state.self_name, count, pending, note)
        if res is True:
            st["alert_open"], st["alert_kind"], st["alert_note"], st["close_pending"] = True, kind, note, False
            st[f"skipped_{kind}"] = False
        elif res is None:
            st[f"skipped_{kind}"] = True

    if p2 is not None:
        harness, p2_path, p2_root = p2
        scan = _SCANNERS[harness](p2_path, root=p2_root)
        if scan.readable:
            if scan.events_seen > 0 and scan.active:
                st["close_pending"] = False
                if not st["alert_open"] and not st.get("skipped_login"):
                    u = _ensure_unread()
                    since = scan.first_refusal_ts if scan.first_refusal_ts is not None else cur_now
                    _open_routed("login", max(1, scan.consecutive_refusals), int(u or 0), format_login_refused_note(since))
            else:
                if scan.events_seen > 0 and scan.last_event_kind == "good":
                    st["skipped_login"] = False
                if st["alert_open"] and st["alert_kind"] == "login" and (
                    (scan.events_seen > 0 and scan.last_event_kind == "good") or st.get("close_pending")
                ):
                    _close_open()

    if unread == 0:
        st["skipped_silent"] = False
        if st["alert_open"] and st["alert_kind"] == "silent":
            _close_open()
        for entry in per_sink.values():
            entry["anchor"], entry["last_growth_at"] = None, max(entry["last_growth_at"], cur_now)

    if st["alert_open"] and st["alert_kind"] == "login":
        return
    if st["alert_open"] and st["alert_kind"] == "silent" and st.get("close_pending"):
        _close_open()
    ledgers = getattr(state, "ledgers", None) or {}
    for sink, session_path, root in p3_sinks:
        led = ledgers.get(sink.name) or {}
        last_send = float(led.get("wake_sent_at") or led.get("last_wake_injected_at") or led.get("last_delivery_at") or 0.0)
        info = _stat_regular(session_path, root)
        if info is None:
            continue
        size, mtime = info
        entry = per_sink.get(sink.name)
        if entry is None:
            anchor = max(last_send, mtime) if (unread != 0 and led.get("wake_outstanding")) else None
            entry = {"size": size, "last_growth_at": mtime, "anchor": anchor, "last_send_seen": last_send}
            per_sink[sink.name] = entry
        elif size > entry["size"]:
            entry["size"], entry["last_growth_at"], entry["anchor"], entry["last_send_seen"] = size, cur_now, None, last_send
            st["skipped_silent"] = False
            if st["alert_open"] and st["alert_kind"] == "silent":
                _close_open()
            continue
        else:
            if unread != 0 and entry["anchor"] is None and (led.get("wake_outstanding") or last_send > entry["last_send_seen"]):
                entry["anchor"] = max(last_send, entry["last_growth_at"])
            entry["last_send_seen"] = last_send
        if entry["anchor"] is not None and (cur_now - entry["anchor"]) >= SILENT_SESSION_S and not st["alert_open"] and not st.get("skipped_silent"):
            u = _ensure_unread()
            if u == 0:
                st["skipped_silent"] = False
                for e in per_sink.values():
                    e["anchor"], e["last_growth_at"] = None, max(e["last_growth_at"], cur_now)
            elif u is not None and u > 0:
                _open_routed("silent", 1, int(u), format_silent_session_note(entry["anchor"]))
