"""Observed quota history; no provider credentials or producer invocations.

A short label (window or plan name) is stored as the reader wrote it.
"""
import io
import json
import math
import os
import re
import stat
import sys
from collections import defaultdict
from datetime import timedelta

from . import _windows_from_document, parse_time, plan_from_document
from .timeline import held_seconds, row_outcome


def _name(value):
    if not value or value in {".", ".."} or any(c in value for c in "/\\:\0"):
        raise ValueError("invalid pool or snapshot basename")
    return value


class RecordError(ValueError):
    """One or more pools failed while recording readings.

    ``pools`` is the tuple of failed pool names, in mapping order.
    Pools that succeeded kept their written rows.
    """

    def __init__(self, pools):
        self.pools = tuple(pools)
        super().__init__("one or more usage pools failed")


def _regular(path, mode):
    if path.is_symlink():
        raise ValueError("symlink is not a usage file")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND if mode == "a+" else os.O_RDONLY
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("usage file is not regular")
        if mode == "a+" and os.name == "posix":
            if info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise ValueError("unsafe history file")
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, mode, encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


# Hard cap for a snapshot read through a symlink (card #2181). The on-disk
# target may be larger, but only the first byte past the cap is read, to
# tell "at cap" from "over cap" without loading an unbounded file.
_SNAPSHOT_LIMIT = 65536


#: Short history labels (card #2181, lab ruling post 133579). A window or
#: plan name is stored as the reader wrote it, but only when it is a short
#: label: at most 64 characters, one line, starting with a letter or digit,
#: using only the signs the readers really write. Windows: 5h/week
#: (codex.py WINDOW_NAMES, also muse.py), rolling/weekly/monthly
#: (opencode.py WINDOW_NAMES), weekly/additional/balance (grok.py _windows),
#: day/month (xai.py read_xai), seven_day (claude.json pool file,
#: tests/test_1806_usage_plans.py), gemini-weekly (google.json quota key,
#: tests/test_1806_usage_plans.py), included/old-only/new-only (cursor.json
#: pool file, tests/test_1806_usage_plans.py), {N}m fallback (codex.py).
#: Plans: Go (opencode.py), pro/plus/ignored-plan under [A-Za-z0-9._-]
#: (codex.py _PLAN_RE, tests/test_2090_codex_app_server_usage.py),
#: "Muse fixture"/"Muse Code Power Usage" (muse.py tier,
#: tests/test_1984_muse_usage.py, tests/test_1806_usage_plans.py),
#: "Google fixture" (google.json plan_tier), Super/"New plan" (cursor.json
#: plan). Union: letters, digits, space, dot, underscore, hyphen.
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")


def _short_label(value):
    """A short history label as the reader wrote it, or None."""
    return value if isinstance(value, str) and _LABEL_RE.fullmatch(value) else None


def _snapshot(path):
    """Open a record() snapshot for reading, allowing one narrow symlink case.

    The link-directly-in-the-usage-folder condition holds by construction:
    record() only ever passes ``directory / <basename>`` here, never a path
    from outside the usage folder. History reads and muse.py keep _regular
    untouched.

    A non-symlink delegates to _regular unchanged. A symlink is allowed on
    posix only, when the LINK itself is owned by the effective uid and the
    folder the link lies in is also owned by the effective uid and carries
    no group/other write bit (no 0o022 bits); the link is resolved exactly
    once, the resolved target is opened with O_RDONLY|O_NOFOLLOW|O_NONBLOCK,
    and the open fd must be a regular file with no group/other write bit
    and a size within the cap. Target ownership is not required. No-follow
    covers only the last path component: a target reached through a linked
    parent folder is still read (lab ruling, card post 133061). Folders
    above the folder the link lies in are trusted (lab ruling, card post
    133579). Every refusal is a ValueError with a constant message naming
    no path or content.
    """
    if not path.is_symlink():
        return _regular(path, "r")
    if os.name != "posix":
        raise ValueError("symlink is not a usage file")
    try:
        if os.lstat(path).st_uid != os.geteuid():
            raise ValueError("unsafe usage symlink")
        folder = os.stat(path.parent)
        if folder.st_uid != os.geteuid():
            raise ValueError("unsafe usage symlink")
        if folder.st_mode & 0o022:
            raise ValueError("unsafe usage symlink")
        resolved = path.parent / os.readlink(path)
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError("unsafe usage symlink") from exc
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("unsafe usage symlink")
            if info.st_mode & 0o022:
                raise ValueError("unsafe usage symlink")
            if info.st_size > _SNAPSHOT_LIMIT:
                raise ValueError("unsafe usage symlink")
            data = b""
            while len(data) <= _SNAPSHOT_LIMIT:
                chunk = os.read(fd, _SNAPSHOT_LIMIT + 1 - len(data))
                if not chunk:
                    break
                data += chunk
            if len(data) > _SNAPSHOT_LIMIT:
                raise ValueError("unsafe usage symlink")
            try:
                text = data.decode("utf-8")
            except ValueError as exc:
                raise ValueError("unsafe usage symlink") from exc
        except ValueError:
            raise
        except OSError as exc:
            raise ValueError("unsafe usage symlink") from exc
    finally:
        os.close(fd)
    return io.StringIO(text)


def _lock(handle, write):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if write else msvcrt.LK_RLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX if write else fcntl.LOCK_SH)


def _readings(doc):
    entries = doc.get("windows", {})
    if not isinstance(entries, dict):
        raise ValueError("invalid usage windows")
    parsed = {w: (pct, end) for w, pct, end, *_ in _windows_from_document(doc) or []}
    for w, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        parsed.setdefault(w, (None, entry.get("resets_at")))
    for w, (pct, end) in parsed.items():
        entry = entries.get(w, {})
        limited = (entry.get("reached") is True or entry.get("state") == "STATE_LIMITED"
                   if "reached" in entry or "state" in entry else None)
        if pct is not None and (not math.isfinite(pct) or pct < 0):
            continue
        yield w, pct, end, limited


def _history(handle, pool):
    rows, bad_windows, bad_times = [], set(), set()
    skipped = 0
    terminated = True
    for line in handle.buffer:
        terminated = line.endswith(b"\n")
        key = at = None
        try:
            row = json.loads(line.decode("utf-8"))
            if not isinstance(row, dict) or row.get("pool") != pool:
                raise ValueError
            window = row.get("window")
            end = parse_time(row.get("resets_at"))
            at = parse_time(row.get("read_at"))
            if isinstance(window, str) and window and end:
                key = (window, end)
            pct = row["used_pct"]
            if (not isinstance(window, str) or not window or not at
                    or (row.get("resets_at") is not None and not end)
                    or (pct is not None and (type(pct) not in (int, float)
                                             or not math.isfinite(pct) or pct < 0))
                    or (row.get("limited") is not None and type(row["limited"]) is not bool)):
                raise ValueError
            rows.append(row)
        except (ValueError, KeyError, OverflowError, RecursionError):
            skipped += 1
            if key is not None or at is None:
                bad_windows.add(key)  # None: no window can be ruled out.
            else:
                bad_times.add(at)
    if skipped:
        print(f"usage: {pool}: skipped {skipped} malformed history line(s)", file=sys.stderr)
    return rows, bad_windows, bad_times, terminated


def record(directory, mapping, now):
    history = directory / "history"
    if history.is_symlink():
        raise ValueError("symlinked history directory")
    history.mkdir(parents=True, mode=0o700, exist_ok=True)
    added = 0
    failed = []
    for pool in mapping["pools"]:
        name = _name(pool["pool"])
        try:
            pending = []
            for filename in pool.get("files", []):
                try:
                    with _snapshot(directory / _name(filename)) as source:
                        doc = json.load(source)
                except FileNotFoundError:
                    continue
                if not isinstance(doc, dict):
                    raise ValueError("invalid usage snapshot")
                read = parse_time(doc.get("read_at"))
                if not read or read > now:
                    continue
                for window, pct, end, limited in _readings(doc):
                    if not _short_label(window):
                        continue
                    moment = parse_time(end)
                    plan = plan_from_document(doc)
                    if plan is not None and not _short_label(plan):
                        plan = "unknown"
                    pending.append(dict(ts=now.isoformat(), pool=name, window=window,
                                        used_pct=pct, resets_at=_iso(moment) if moment else None,
                                        read_at=read.isoformat(), plan=plan, limited=limited))
            if not pending:
                continue
            with _regular(history / (name + ".jsonl"), "a+") as out:
                _lock(out, True)
                out.seek(0)
                rows, _, _, terminated = _history(out, name)
                seen = {(r["window"], parse_time(r["read_at"])) for r in rows}
                for row in pending:
                    key = (row["window"], parse_time(row["read_at"]))
                    if key in seen:
                        continue
                    if not terminated:
                        out.write("\n")
                        terminated = True
                    out.write(json.dumps(row, allow_nan=False) + "\n")
                    seen.add(key)
                    added += 1
        except FileNotFoundError:
            raise
        except (ValueError, OSError, OverflowError, RecursionError):
            failed.append(name)
    if failed:
        raise RecordError(failed)
    return added


def _iso(t):
    return t.isoformat().replace("+00:00", "Z") if t else None


def _start(window, end, previous):
    duration = {"5h": 5, "week": 168, "weekly": 168, "7d": 168, "day": 24, "daily": 24}
    if window.lower() in duration:
        return end - timedelta(hours=duration[window.lower()])
    if window.lower() in {"month", "monthly"} and end.day == 1:
        return (end - timedelta(days=1)).replace(day=1)
    return previous


def _work(rows, cells, shared, start, end, pct):
    if rows is None or start is None:
        return None, "unavailable", False
    steps = {}
    seen = set()
    shared_work = False
    for row in rows:
        closer = row.get("closed_by")
        closed = parse_time(row.get("closed_at"))
        if closer not in cells or not closed or not start <= closed < end:
            continue
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        shared_work |= closer in shared
        step = row.get("step")
        if step not in ("build", "validate", "plan-review", "spec-review"):
            step = "other"
        bucket = steps.setdefault(step, {"by_outcome": {}, "held_seconds": 0})
        outcome = row_outcome(row)
        counts = bucket["by_outcome"]
        counts[outcome] = counts.get(outcome, 0) + 1
        held = held_seconds(row)
        if held is None or bucket["held_seconds"] is None:
            bucket["held_seconds"] = None
        else:
            bucket["held_seconds"] += held
    mixed = len(steps) > 1
    total = (sum(b["held_seconds"] for b in steps.values())
             if all(b["held_seconds"] is not None for b in steps.values()) else None)
    for b in steps.values():
        allocation = pct
        if mixed:
            allocation = pct * b["held_seconds"] / total if pct is not None and total else None
        b["allocated_pct"] = allocation
        b["rows_per_10pct"] = sum(b["by_outcome"].values()) * 10 / allocation if allocation else None
        if b["rows_per_10pct"] is not None:
            b["rate_label"] = "ESTIMATE"
    return steps, "ESTIMATE" if steps else "no closed rows", shared_work


def completed(directory, mapping, rows, *, now, pool_name=None, windows=None):
    pools = mapping["pools"]
    if pool_name and pool_name.casefold() not in {p["pool"].casefold() for p in pools}:
        raise ValueError("unknown pool")
    memberships = defaultdict(set)
    for pool in pools:
        for cell in pool.get("cells", []):
            memberships[cell].add(pool["pool"])
    shared = {c for c, names in memberships.items() if len(names) > 1}
    history = directory / "history"
    if history.is_symlink():
        raise ValueError("symlinked history directory")
    result = []
    for pool in pools:
        name = _name(pool["pool"])
        if pool_name and name.casefold() != pool_name.casefold():
            continue
        groups = defaultdict(list)
        try:
            with _regular(history / (name + ".jsonl"), "r") as f:
                _lock(f, False)
                samples, bad_windows, bad_times, _ = _history(f, name)
                for sample in samples:
                    end, read = parse_time(sample["resets_at"]), parse_time(sample["read_at"])
                    if sample["pool"] == name and end and read and read < end <= now:
                        groups[sample["window"], end].append((read, sample))
        except FileNotFoundError:
            continue
        stale = timedelta(hours=pool.get("stale_after_hours", mapping["stale_after_hours"]))
        pool_rows = rows(pool.get("cells", [])) if groups and callable(rows) else rows
        prior = {}
        periods = []
        for (window, end), samples in sorted(groups.items(), key=lambda item: (item[0][1], item[0][0])):
            start = _start(window, end, prior.get(window))
            prior[window] = end
            samples = sorted(((t, s) for t, s in samples if not start or start <= t),
                             key=lambda pair: pair[0])
            if not samples:
                continue
            stamps = ([start] if start else []) + [t for t, _ in samples] + [end]
            incomplete = (start is None or None in bad_windows or (window, end) in bad_windows
                          or any(start <= t < end for t in bad_times)
                          or any(b - a > min(stale, (end - start) / 10)
                                 for a, b in zip(stamps, stamps[1:])))
            hit = next((t for t, s in samples if s.get("limited") is True or
                        (s["used_pct"] is not None and s["used_pct"] >= 100)), None)
            pct = max((s["used_pct"] for _, s in samples if s["used_pct"] is not None), default=None)
            observable = all(s["used_pct"] is not None or s.get("limited") is not None for _, s in samples)
            steps, attribution, overlap = _work(pool_rows, pool.get("cells", []), shared, start, end,
                                                None if incomplete else pct)
            periods.append(dict(pool=name, window=window, starts_at=_iso(start), resets_at=_iso(end),
                                coverage="INCOMPLETE" if incomplete else "COMPLETE", used_pct=pct,
                                cap_hit="unknown" if incomplete else "yes" if hit else "no" if observable else "unknown",
                                hit_at=_iso(hit), seconds_to_hit=(hit-start).total_seconds() if hit and start else None,
                                membership="SHARED" if overlap else "not shared" if steps is not None else "unavailable",
                                attribution=attribution, steps=steps))
        result.extend(list(reversed(periods))[:windows])
    return result


def render(periods):
    def show(value):
        return "unavailable" if value is None else str(value)
    for p in periods:
        print(f"{p['pool']} / {p['window']} ending {p['resets_at']} [{p['coverage']}]: "
              f"observed consumed %={show(p['used_pct'])}; cap hit={p['cap_hit']}; "
              f"first hit={show(p['hit_at'])}; seconds to hit={show(p['seconds_to_hit'])}; "
              f"work={p['attribution']}; membership={p['membership']}")
        for step, b in sorted((p["steps"] or {}).items()):
            print(f"  {step}: closed by outcome={b['by_outcome']}; held seconds={show(b['held_seconds'])}; "
                  f"allocated %={show(b['allocated_pct'])}; rows per 10% (ESTIMATE)={show(b['rows_per_10pct'])}")
    if not periods:
        print("No completed windows in recorded history.")
