"""Card #1445 phase 1b — Codex rollout reader, writing ``openai.json``.

Source (design post 103202, card #2031): every ``~/.codex/sessions/**/rollout-*.jsonl``.
From each file take the LAST event carrying rate limits (``payload.rate_limits``
or ``payload.info.rate_limits``); the reading with the newest event time wins,
not the newest file (a resumed session keeps its old dated name and can be the
newest file while holding an old reading). Each window is mapped by its
``window_minutes`` (10080 -> ``week``, 300 -> ``5h``).

``read_at`` is that event's own timestamp, so a fallback to an older
rollout is shown at its real age (STALE past the threshold) rather than
stamped with the sync clock. When the event has no timestamp, ``read_at``
is the rollout file's mtime and the document's ``source`` says so.

Writes NOTHING (no file, no partial) when no rollout anywhere carries a
mappable rate_limits event. A newest file whose rate_limits cannot be
mapped (used_percent present but resets_at absent, so the windows dict is
empty) falls through to the next older rollout that CAN be mapped, the
same way an empty file does. The write is atomic (temp file + rename).
Only the rate_limits figures are copied into openai.json: any other
payload keys (session text, credentials, tool I/O) are never read or written.
"""

from __future__ import annotations

import json
import math
import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

PROVIDER = "openai"
SOURCE = "codex rollout JSONL token_count.rate_limits"
# Used only when the rate_limits event itself has no timestamp. The table
# then ages the reading by the file mtime, and source records that fact.
SOURCE_FROM_FILE_MTIME = (
    SOURCE
    + " (read_at is the rollout file mtime; the rate_limits event had no timestamp)"
)
SOURCE_APP_SERVER = "codex app-server account/rateLimits/read"
SOURCE_FALLBACK_NOTE = " (fallback after codex app-server failed)"
ALLOWED_APP_SERVER_METHODS: tuple[str, ...] = (
    "initialize",
    "initialized",
    "account/rateLimits/read",
)
DEFAULT_APP_SERVER_TIMEOUT = 10.0
_PLAN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_APP_SERVER_LINES = 256
_MAX_APP_SERVER_LINE_BYTES = 1024 * 1024
FILENAME = "openai.json"

#: window_minutes -> window name in openai.json (same names as muse.json).
WINDOW_NAMES = {10080: "week", 300: "5h"}


def _iso_z(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_precise(moment: datetime) -> str:
    """UTC ISO Z: microseconds only when the source carries them.

    Card #2126 finding C: whole-second sources render byte-identical
    to the old seconds format (old snapshot comparisons must not
    churn); a source with fractional seconds keeps ``.ffffff`` so the
    strictly-newer-read comparison distinguishes same-second updates.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    if moment.microsecond:
        return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _resets_to_iso(value):
    """Epoch seconds -> UTC ISO Z (like muse.json). Strings pass through."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return _iso_precise(
                datetime.fromtimestamp(value, tz=timezone.utc))
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def codex_sessions_dir(explicit: "str | Path | None" = None) -> Path:
    """Where the rollout logs live. Tests pass an explicit tmp dir."""
    if explicit is not None:
        return Path(explicit)
    return Path.home() / ".codex" / "sessions"


def rollouts_newest_first(sessions_dir: "str | Path") -> list:
    """All rollout-*.jsonl, newest BY MTIME first (name breaks ties)."""
    root = Path(sessions_dir)
    if not root.is_dir():
        return []
    candidates = [p for p in root.rglob("rollout-*.jsonl") if p.is_file()]
    candidates.sort(key=lambda p: (p.stat().st_mtime, str(p)), reverse=True)
    return candidates


def newest_rollout(sessions_dir: "str | Path") -> "Path | None":
    """Newest rollout-*.jsonl BY MTIME, or None. Never by name."""
    ordered = rollouts_newest_first(sessions_dir)
    return ordered[0] if ordered else None


def _rate_limits_of(record) -> "dict | None":
    """The rate_limits payload of one JSONL event, or None."""
    if not isinstance(record, dict):
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    direct = payload.get("rate_limits")
    if isinstance(direct, dict):
        return direct
    info = payload.get("info")
    if isinstance(info, dict):
        nested = info.get("rate_limits")
        if isinstance(nested, dict):
            return nested
    return None


def last_rate_limits(rollout_path: "str | Path") -> "tuple | None":
    """The LAST event carrying rate_limits, as ``(limits, timestamp)``.

    ``timestamp`` is the event's own top-level ``timestamp`` field (or
    None when that field is absent). It is kept so openai.json can age
    the reading by the event, not by the moment the sync happened to run.
    """
    found = None
    try:
        # Strict per-line decode: an undecodable line (a cut UTF-8 tail, #9093,
        # or a bad byte inside a quoted field, #9096) is skipped alone; every
        # other line, a literal U+FFFD included, is read as written.
        with open(rollout_path, "rb") as handle:
            for raw in handle:
                try:
                    line = raw.decode("utf-8").strip()
                except UnicodeDecodeError:
                    continue
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                limits = _rate_limits_of(record)
                if limits is not None:
                    stamp = record.get("timestamp") if isinstance(record, dict) else None
                    found = (limits, stamp)
    except OSError:
        return None
    return found


def _read_moment(rollout_path, event_timestamp):
    """``(datetime, source)`` for one rollout, or None if mtime is unreadable.

    The event timestamp wins. When the event has no timestamp (missing,
    blank, or unparseable), the rollout file's mtime is the reading time
    and ``source`` says so. Never the sync clock.
    """
    from swarph_cli.usage import parse_time

    parsed = parse_time(event_timestamp)
    if parsed is not None:
        return parsed, SOURCE
    try:
        mtime = Path(rollout_path).stat().st_mtime
        moment = datetime.fromtimestamp(mtime, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None
    return moment, SOURCE_FROM_FILE_MTIME


def windows_from_rate_limits(rate_limits: dict) -> dict:
    """{window_name: {used_percentage, resets_at}} mapped by window_minutes."""
    import math as _math

    windows = {}
    for entry in rate_limits.values():
        if not isinstance(entry, dict):
            continue
        minutes = entry.get("window_minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
            continue
        minutes = int(minutes)
        name = WINDOW_NAMES.get(minutes, f"{minutes}m")
        used = entry.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        if not _math.isfinite(float(used)):
            continue
        resets = _resets_to_iso(entry.get("resets_at"))
        if resets is None:
            continue
        windows[name] = {"used_percentage": float(used), "resets_at": resets}
    return windows


def build_document(rate_limits: dict, *, read_at: datetime,
                   source: "str | None" = None) -> dict:
    """The openai.json body. Empty windows dict when nothing mappable.

    ``read_at`` is the rate_limits event's own timestamp, or the rollout
    file's mtime when that event has none. It is not the sync clock: a
    fallback to an older rollout must show that reading's real age.
    """
    from swarph_cli.usage import plan_from_document

    return {
        "provider": PROVIDER,
        "source": source or SOURCE,
        "plan": plan_from_document(rate_limits),
        "read_at": _iso_precise(read_at),
        "windows": windows_from_rate_limits(rate_limits),
    }


def _build_openai_document(*, sessions_dir=None,
                           read_at=None) -> "tuple | None":
    """The openai.json body for the newest mappable reading, or None.

    Returns ``(document, rollout)``. No usage-dir I/O: acquisition only
    (rollout reads tolerate per-file OSError exactly as before). None
    means NO_EVIDENCE (no file anywhere, or no mappable rate_limits
    event in any rollout).
    """
    rollout = None
    document = None
    best_moment = None
    # Every rollout is read (about 3 s for 1.1 GB on lab-ovh, sync-only caller):
    # the newest-mtime file is not always the newest reading (12-12: a resumed
    # June session's last reading was 07-01 while another file held 12-11), and
    # file mtime does not bound event time under clock skew (#9090 F1).
    for candidate in rollouts_newest_first(codex_sessions_dir(sessions_dir)):
        found = last_rate_limits(candidate)
        if found is None:
            continue
        limits, event_ts = found
        resolved = _read_moment(candidate, event_ts)
        if resolved is None:
            continue
        moment, source = resolved
        # Rank by the reading's own time; a caller's read_at only labels the
        # output (#9090 F2).
        if read_at is not None:
            draft = build_document(limits, read_at=read_at, source=SOURCE)
        else:
            draft = build_document(limits, read_at=moment, source=source)
        if not draft["windows"]:
            # Present but unmappable. Same as an empty file: keep walking.
            continue
        if best_moment is None or moment > best_moment:  # ties keep the newer mtime
            rollout, document, best_moment = candidate, draft, moment
    if rollout is None or document is None:
        return None
    return document, rollout


def _write_document_strict(target_dir: Path, document: dict) -> Path:
    """Atomically write FILENAME into target_dir. Raises OSError.

    Card #2126: the sync path classifies a target-side write failure as
    IO_ERROR (sync rc 1, no generation), distinct from NO_EVIDENCE (None,
    no write attempted). The public wrapper below keeps the historic
    swallow-into-None for its other callers.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / FILENAME
    fd, tmp_name = tempfile.mkstemp(dir=str(target_dir),
                                    prefix=FILENAME + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            # allow_nan=False: a non-finite slip refuses (ValueError,
            # mapped to OSError below) instead of writing an
            # Infinity/NaN token.
            try:
                json.dump(document, handle, indent=2, allow_nan=False)
            except ValueError as exc:
                raise OSError(f"non-finite value in {FILENAME}: "
                              f"{exc}") from exc
            handle.write("\n")
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def write_openai_json_strict(*, sessions_dir=None, usage_dir=None,
                             read_at=None) -> "dict | None":
    """Strict sync-path writer: None on NO_EVIDENCE, raises OSError on IO_ERROR.

    Returns {"path", "windows", "rollout"} on a write, None when nothing
    was written (no file anywhere, or no mappable rate_limits event in
    any rollout — and then no file or partial is created).
    """
    from swarph_cli.usage import default_usage_dir

    built = _build_openai_document(sessions_dir=sessions_dir, read_at=read_at)
    if built is None:
        return None
    document, rollout = built
    target_dir = Path(usage_dir) if usage_dir is not None else default_usage_dir()
    target = _write_document_strict(target_dir, document)
    return {"path": str(target), "windows": document["windows"],
            "rollout": str(rollout)}


def write_openai_json(*, sessions_dir=None, usage_dir=None,
                       read_at=None) -> "dict | None":
    """Write openai.json from the newest mappable rate_limits reading.

    Every rollout's LAST rate_limits event is a candidate reading, ranked
    by that event's own timestamp (the file mtime when the event has none);
    equal times keep the newer-mtime file. A rollout with no rate_limits
    event, or whose rate_limits cannot be mapped (windows empty, for
    example used_percent present but resets_at absent), is skipped. A
    resumed session keeps its old dated name and can be the newest file
    while holding an old reading, so mtime alone never picks the winner.

    ``read_at`` in the written file is the chosen event's own timestamp.
    When that event has no timestamp it is the rollout file's mtime, and
    ``source`` says so. The optional ``read_at`` argument overrides that
    clock for a caller that already resolved one; the default is never
    ``datetime.now``.

    Returns {"path", "windows", "rollout"} on a write, None when nothing
    was written (no file anywhere, or no mappable rate_limits event in
    any rollout — and then no file or partial is created). Never raises
    on I/O: a reader that crashes the table is worse than a missing pool.
    """
    try:
        return write_openai_json_strict(sessions_dir=sessions_dir,
                                        usage_dir=usage_dir,
                                        read_at=read_at)
    except OSError:
        return None


def _client_version() -> str:
    """Return the swarph-cli version string for app-server initialize."""
    try:
        from swarph_cli import __version__

        if isinstance(__version__, str) and __version__.strip():
            return __version__.strip()
    except Exception:
        pass
    return "0.0.0"


def _encode_app_server_message(
    method: str,
    *,
    request_id: int | None = None,
    params: dict | None = None,
) -> bytes:
    """Serialize one allowlisted JSON-RPC message for codex app-server."""
    if not isinstance(method, str) or method not in ALLOWED_APP_SERVER_METHODS:
        raise ValueError(f"disallowed codex app-server method: {method!r}")
    if request_id is not None:
        payload: dict = {"id": request_id, "method": method}
    else:
        payload = {"method": method}
    if params is not None:
        payload["params"] = params
    return (
        json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        + b"\n"
    )


def _terminate_process(proc: subprocess.Popen) -> None:
    """Close stdio pipes, terminate the child process group, and reap it."""
    for pipe in (proc.stdin, proc.stdout):
        if pipe is None:
            continue
        try:
            pipe.close()
        except OSError:
            pass
    if proc.poll() is None:
        sent = False
        if os.name == "posix" and hasattr(os, "killpg"):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                sent = True
            except ProcessLookupError:
                sent = True
            except OSError:
                sent = False
        if not sent:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            killed = False
            if os.name == "posix" and hasattr(os, "killpg"):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    killed = True
                except ProcessLookupError:
                    killed = True
                except OSError:
                    killed = False
            if not killed:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass


def _decode_json_dict_line(raw_line: bytes) -> "dict | None":
    """Decode one UTF-8 JSON object line, rejecting non-UTF-8/non-dict/oversized."""
    if len(raw_line) > _MAX_APP_SERVER_LINE_BYTES:
        return None
    try:
        text = raw_line.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None
    try:
        msg = json.loads(text)
    except ValueError:
        return None
    if not isinstance(msg, dict):
        return None
    return msg


def _read_json_line(stream, buf: bytearray, deadline: float) -> "dict | None":
    """Read one JSON object line from ``stream`` before monotonic ``deadline``."""
    if time.monotonic() >= deadline:
        return None
    if os.name == "posix":
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            return None
        nl = buf.find(b"\n")
        if nl == -1:
            if len(buf) > _MAX_APP_SERVER_LINE_BYTES:
                return None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(fd, selectors.EVENT_READ)
                        events = selector.select(timeout=remaining)
                except (OSError, ValueError):
                    return None
                if not events:
                    return None
                try:
                    chunk = os.read(fd, 65536)
                except InterruptedError:
                    continue
                except OSError:
                    return None
                if not chunk:
                    return None
                buf.extend(chunk)
                nl = buf.find(b"\n")
                if nl != -1:
                    break
                if len(buf) > _MAX_APP_SERVER_LINE_BYTES:
                    return None
        raw_line = bytes(buf[:nl])
        del buf[: nl + 1]
        return _decode_json_dict_line(raw_line)

    # Non-POSIX fallback: bounded readline on binary stream.
    try:
        raw = stream.readline(_MAX_APP_SERVER_LINE_BYTES + 1)
    except OSError:
        return None
    if time.monotonic() >= deadline or not raw or not raw.endswith(b"\n"):
        return None
    return _decode_json_dict_line(raw[:-1])


def _windows_from_app_server_snapshot(snapshot: dict) -> dict:
    """Map only primary/secondary RateLimitWindow entries from one snapshot."""
    windows: dict[str, dict] = {}
    for key in ("primary", "secondary"):
        entry = snapshot.get(key)
        if not isinstance(entry, dict):
            continue
        minutes = entry.get("windowDurationMins")
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
            continue
        if not math.isfinite(float(minutes)):
            continue
        minutes_int = int(minutes)
        name = WINDOW_NAMES.get(minutes_int, f"{minutes_int}m")
        used = entry.get("usedPercent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        if not math.isfinite(float(used)):
            continue
        resets = _resets_to_iso(entry.get("resetsAt"))
        if resets is None:
            continue
        windows[name] = {"used_percentage": float(used), "resets_at": resets}
    return windows


def _document_from_app_server_result(
    result: dict,
    *,
    answer_at: datetime,
) -> "dict | None":
    """Build the 5-key openai.json dict from account/rateLimits/read result.

    Only ``primary``, ``secondary``, and allowlisted ``planType`` are read.
    Account IDs, reset credits, upsell metadata, and auth fields are ignored.
    Returns ``None`` if no candidate snapshot carries a mapped ``week`` window.
    """
    if not isinstance(result, dict):
        return None
    candidates: list = []
    primary_snapshot = result.get("rateLimits")
    if isinstance(primary_snapshot, dict):
        candidates.append(primary_snapshot)
    by_limit_id = result.get("rateLimitsByLimitId")
    if isinstance(by_limit_id, dict):
        codex_snapshot = by_limit_id.get("codex")
        if isinstance(codex_snapshot, dict):
            candidates.append(codex_snapshot)

    for snapshot in candidates:
        windows = _windows_from_app_server_snapshot(snapshot)
        if "week" not in windows:
            continue
        raw_plan = snapshot.get("planType")
        plan: "str | None" = None
        if isinstance(raw_plan, str):
            stripped = raw_plan.strip()
            if _PLAN_RE.fullmatch(stripped):
                plan = stripped
        return {
            "provider": PROVIDER,
            "source": SOURCE_APP_SERVER,
            "plan": plan,
            "read_at": _iso_precise(answer_at),
            "windows": windows,
        }
    return None


def read_app_server_rate_limits(
    *,
    codex_bin: "str | Path" = "codex",
    timeout: float = DEFAULT_APP_SERVER_TIMEOUT,
    now: "datetime | None" = None,
    env: "dict[str, str] | None" = None,
) -> "dict | None":
    """Read rate limits via ``codex app-server --stdio`` using allowlisted RPCs.

    Never raises on missing binary, OS error, timeout, or protocol error.
    """
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(float(timeout))
        or float(timeout) <= 0
    ):
        return None
    deadline = time.monotonic() + float(timeout)
    spawn_kwargs: dict = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "start_new_session": (os.name == "posix"),
    }
    if env is not None:
        spawn_kwargs["env"] = env
    try:
        proc = subprocess.Popen(
            [str(codex_bin), "app-server", "--stdio"],
            **spawn_kwargs,
        )
    except OSError:
        return None

    buf = bytearray()
    lines_read = 0
    try:
        if proc.stdin is None or proc.stdout is None:
            return None

        init_msg = _encode_app_server_message(
            "initialize",
            request_id=1,
            params={
                "clientInfo": {
                    "name": "swarph-cli",
                    "version": _client_version(),
                }
            },
        )
        try:
            proc.stdin.write(init_msg)
            proc.stdin.flush()
        except OSError:
            return None

        init_resp = None
        while lines_read < _MAX_APP_SERVER_LINES:
            msg = _read_json_line(proc.stdout, buf, deadline)
            if msg is None:
                return None
            lines_read += 1
            msg_id = msg.get("id")
            if isinstance(msg_id, bool) or msg_id != 1:
                continue
            if msg.get("error") is not None:
                return None
            init_resp = msg
            break
        if init_resp is None:
            return None

        initialized_msg = _encode_app_server_message("initialized")
        read_msg = _encode_app_server_message(
            "account/rateLimits/read",
            request_id=2,
        )
        try:
            proc.stdin.write(initialized_msg)
            proc.stdin.flush()
            proc.stdin.write(read_msg)
            proc.stdin.flush()
        except OSError:
            return None

        read_resp = None
        while lines_read < _MAX_APP_SERVER_LINES:
            msg = _read_json_line(proc.stdout, buf, deadline)
            if msg is None:
                return None
            lines_read += 1
            msg_id = msg.get("id")
            if isinstance(msg_id, bool) or msg_id != 2:
                continue
            if msg.get("error") is not None or not isinstance(msg.get("result"), dict):
                return None
            read_resp = msg
            break
        if read_resp is None:
            return None

        answer_at = now if now is not None else datetime.now(timezone.utc)
        return _document_from_app_server_result(
            read_resp["result"],
            answer_at=answer_at,
        )
    finally:
        _terminate_process(proc)


def write_openai_json_with_app_server_strict(
    *,
    sessions_dir=None,
    usage_dir=None,
    codex_bin: "str | Path" = "codex",
    timeout: float = DEFAULT_APP_SERVER_TIMEOUT,
    now: "datetime | None" = None,
    read_at: "datetime | None" = None,
    env: "dict[str, str] | None" = None,
) -> "dict | None":
    """Write ``openai.json`` from app-server, falling back to rollout logs.

    Raises ``OSError`` on target-side write failures; returns ``None`` without
    writing when both app-server and rollout logs yield no mappable reading.
    """
    from swarph_cli.usage import default_usage_dir

    document = read_app_server_rate_limits(
        codex_bin=codex_bin,
        timeout=timeout,
        now=(read_at or now),
        env=env,
    )
    target_dir = Path(usage_dir) if usage_dir is not None else default_usage_dir()
    if document is not None:
        target = _write_document_strict(target_dir, document)
        return {
            "path": str(target),
            "windows": document["windows"],
            "rollout": None,
            "source": document["source"],
        }

    built = _build_openai_document(sessions_dir=sessions_dir, read_at=read_at)
    if built is None:
        return None
    fallback_doc, rollout = built
    fallback_doc["source"] = fallback_doc["source"] + SOURCE_FALLBACK_NOTE
    target = _write_document_strict(target_dir, fallback_doc)
    return {
        "path": str(target),
        "windows": fallback_doc["windows"],
        "rollout": str(rollout),
        "source": fallback_doc["source"],
    }


def write_openai_json_with_app_server(
    *,
    sessions_dir=None,
    usage_dir=None,
    codex_bin: "str | Path" = "codex",
    timeout: float = DEFAULT_APP_SERVER_TIMEOUT,
    now: "datetime | None" = None,
    read_at: "datetime | None" = None,
    env: "dict[str, str] | None" = None,
) -> "dict | None":
    """Best-effort wrapper over ``write_openai_json_with_app_server_strict``."""
    try:
        return write_openai_json_with_app_server_strict(
            sessions_dir=sessions_dir,
            usage_dir=usage_dir,
            codex_bin=codex_bin,
            timeout=timeout,
            now=now,
            read_at=read_at,
            env=env,
        )
    except OSError:
        return None
