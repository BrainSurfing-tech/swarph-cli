"""Card #1445 phase 1b — usage pools: map, rows, table, burn.

One table over ``~/swarph_state/usage/*.json``: pool, used %, resets (UTC
and in-hours from now), read age, burn per hour when two readings exist.
A reading older than its pool's ``stale_after_hours`` (from the data file) is
marked STALE in its row, never presented as current. A pool with no file
still appears as missing, visibly not current. Burn is never negative:
when used% drops or the window resets_at moves between the snapshot and
the current reading — or the snapshot's source differs from the current
source, including a change from null to a value — the burn stays blank
and the row carries a RESET marker (text note and JSON ``reset`` flag).
A used rise with an unchanged or null resets_at keeps the burn. Limit
that remains: a rise right after a reset, with no resets_at to compare,
cannot be told apart from ordinary burn. Re-showing the same reading
carries the last burn forward; the snapshot only advances on a strictly
newer read.

The cell-to-pool map lives in the packaged ``pools.json`` DATA file (an
optional ``.pools.local.json`` dotfile in the usage dir replaces it), so
editing the map never requires a code change.

``swarph usage sync`` also reads the opencode Go usage file (default
``/var/lib/swarph-usage/opencode-go.json``, override with
``--opencode-file`` or ``SWARPH_OPENCODE_USAGE_FILE``) and writes
``opencode.json`` in this same pool shape. ``read_at`` is that file
body's ``read_at``, not the file mtime and not the sync clock. A
missing, NaN, or Infinity percent is omitted, never stored as a fresh
zero.

Keep ``openai.json`` under the 6h STALE mark by running sync on a user
crontab or a user systemd timer. This package installs neither. Cron's
PATH is ``/usr/bin:/bin``, so both schedule forms call swarph by the
absolute path from ``command -v swarph``. On Lab-ovh that path is
``/home/ubuntu/.local/bin/swarph``. A reading is STALE only when its age
is greater than ``stale_after_hours`` (6), so a 4h cadence stays inside
the mark. A reading stamped in the future (negative age) is skew, never
fresh.

    0 */4 * * * /home/ubuntu/.local/bin/swarph usage sync

The user timer equivalent is OnCalendar=*-*-* 00/4:00:00 with:

    ExecStart=/home/ubuntu/.local/bin/swarph usage sync

The roster push that ``sync`` performs writes as ONE service identity
named ``quota-writer`` (service_push, quota fields only — never per-peer
or operator credentials); minting it is a commander step.
"""

from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

try:  # py3.9+; the packaged-resource reader, wheel-safe like guide.py
    from importlib.resources import files as _files
except ImportError:  # pragma: no cover - floor is 3.10
    _files = None  # type: ignore[assignment]

_PACKAGE = "swarph_cli.usage"
_POOLS_FILENAME = "pools.json"
_LOCAL_OVERRIDE = ".pools.local.json"
#: Pool-file namespace vs input namespace (card #2126 A6): input-kind
#: names live here and are DISJOINT from pool filenames. The pool-map
#: validator (input AND stored-history read, same schema function)
#: rejects pool file names that collide with this set, so a reserved
#: name is the input, handled once — never a pool file.
RESERVED_INPUT_NAMES = ("xai-key-map.json",)
#: Pool filenames: visible, suffixed, no separators (card #2126 A6).
_POOL_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.json")
SNAPSHOT_NAME = ".usage-last-seen.json"

#: User crontab. Every 4h stays inside the 6h STALE mark (age > 6h).
#: Cron PATH is /usr/bin:/bin, so the command is the absolute path from
#: `command -v swarph` (Lab-ovh: /home/ubuntu/.local/bin/swarph).
SYNC_CRON_LINE = "0 */4 * * * /home/ubuntu/.local/bin/swarph usage sync"
#: User systemd timer ExecStart. Same absolute path as SYNC_CRON_LINE.
SYNC_TIMER_EXECSTART = (
    "ExecStart=/home/ubuntu/.local/bin/swarph usage sync"
)

STATUS_OK = "ok"
STATUS_STALE = "stale"
STATUS_MISSING = "missing"


def _finite_number(value):
    """Finite float or None: absent/non-numeric/non-finite -> None.

    Card #2126 finding 6: a huge int whose ``float()`` overflows, a
    NaN/Infinity literal, or a non-numeric value never reaches a row —
    the window is skipped (or the burn withheld), so view JSON never
    carries Infinity and derivation never crashes.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def default_state_root() -> Path:
    """The codebase's state-root override (cf. wake_watchdog.py)."""
    raw = os.environ.get("SWARPH_STATE_ROOT")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / "swarph_state"


def default_usage_dir(state_root: "str | Path | None" = None) -> Path:
    """``<state-root>/usage`` — where the per-pool JSON readings live."""
    root = Path(state_root).expanduser() if state_root else default_state_root()
    return root / "usage"


def _packaged_pools_text() -> str:
    if _files is not None:
        try:
            return (_files(_PACKAGE) / _POOLS_FILENAME).read_text(encoding="utf-8")
        except (OSError, ValueError):
            pass
    # Source-tree fallback (editable checkout without importlib.resources).
    here = Path(__file__).resolve().parent / _POOLS_FILENAME
    return here.read_text(encoding="utf-8")


def _validate_stale_after_hours(stale, label: str) -> None:
    if isinstance(stale, bool) or not isinstance(stale, (int, float)):
        raise ValueError(f"{label}: stale_after_hours is not a number")
    # NaN and ±inf pass the isinstance check (they are floats) but
    # `age_h > nan` is never true, so a days-old reading stayed status ok.
    # Non-positive thresholds are not a duration.
    # Card #2126 v9 B1: positivity is checked BEFORE any float()
    # conversion (int comparison is exact at any magnitude), so
    # -(10**400) refuses exactly like -1 does. NaN compares False to
    # `<= 0`, so it still reaches the finite check and refuses there.
    # Card #2126 A6: a huge positive int (10**400) overflows float() —
    # it is accepted here (never a traceback) and derivation degrades
    # it to always-STALE (row non-ok).
    if stale <= 0:
        raise ValueError(
            f"{label}: stale_after_hours must be positive")
    try:
        finite = math.isfinite(float(stale))
    except (OverflowError, ValueError, ArithmeticError):
        return
    if not finite:
        raise ValueError(
            f"{label}: stale_after_hours must be finite "
            f"(not NaN or infinite)")


def _dup_hook(pairs):
    """Duplicate-key rejection for pool-map JSON (card #2126 finding B)."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r}")
        obj[key] = value
    return obj


def _loads_pool_map(text: str) -> dict:
    """Strict pool-map parse: duplicate keys rejected (finding B)."""
    return json.loads(text, object_pairs_hook=_dup_hook)


def _validate_pool_map(data, *, where: str) -> dict:
    """Shape-check a pool map; ValueError names the bad entry, never KeyError.

    Card #2126 A6: pool file names live in a namespace DISJOINT from
    input-kind names — hidden dotfiles, names outside
    ``^[A-Za-z0-9][A-Za-z0-9._-]*\\.json$``, names colliding with the
    reserved input set, duplicate names across pools, and path
    separators are all rejected here, for the input map AND the
    stored-history read (same schema function).
    """
    if not isinstance(data, dict) or not isinstance(data.get("pools"), list):
        raise ValueError(f"pool map {where} has no pools list")
    _validate_stale_after_hours(data.get("stale_after_hours", 6), f"pool map {where}")
    seen_names = set()
    seen_files: dict = {}
    for index, entry in enumerate(data["pools"]):
        label = f"pool map {where} entry #{index}"
        if not isinstance(entry, dict):
            raise ValueError(f"{label} is not an object")
        name = entry.get("pool")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{label} has no 'pool' name")
        if name in seen_names:
            raise ValueError(
                f"{label} duplicates pool name {name!r} "
                f"(the second entry's cells would be dropped)")
        seen_names.add(name)
        producer = entry.get("producer")
        if producer is not None and (not isinstance(producer, str) or not producer.strip()):
            raise ValueError(f"{label} ({name}): producer must be a name or null")
        if "producer_live" in entry and not isinstance(entry["producer_live"], bool):
            raise ValueError(f"{label} ({name}): producer_live must be a boolean")
        cadence = entry.get("cadence")
        if cadence is not None and (not isinstance(cadence, str) or not cadence.strip()):
            raise ValueError(f"{label} ({name}): cadence must be a label or null")
        if "stale_after_hours" in entry:
            _validate_stale_after_hours(entry["stale_after_hours"], f"{label} ({name})")
        for key in ("files", "providers", "cells"):
            if key in entry and not isinstance(entry[key], list):
                raise ValueError(
                    f"{label} ({name}): {key!r} is not a list")
            if isinstance(entry.get(key), list):
                seen_items = set()
                for item in entry[key]:
                    if not isinstance(item, str):
                        raise ValueError(
                            f"{label} ({name}): {key!r} holds "
                            f"a non-string entry")
                    if item in seen_items:
                        raise ValueError(
                            f"{label} ({name}): {key!r} holds "
                            f"a duplicate entry {item!r}")
                    seen_items.add(item)
                    if key == "files":
                        _validate_pool_filename(
                            item, label, name, where, seen_files)
    return data


def _validate_pool_filename(item: str, label: str, pool: str, where: str,
                            seen_files: dict) -> None:
    """One pool file name: visible, suffixed, unreserved, unshared."""
    if ("/" in item or "\\" in item or item.startswith(".")
            or not _POOL_FILE_RE.fullmatch(item)):
        raise ValueError(
            f"{label} ({pool}): pool map {where} file {item!r} is not "
            f"a pool filename (must match "
            f"{_POOL_FILE_RE.pattern!r}, never a dotfile)")
    if item in RESERVED_INPUT_NAMES:
        raise ValueError(
            f"{label} ({pool}): pool map {where} file {item!r} is "
            f"a reserved input name, not a pool file")
    if item in seen_files:
        raise ValueError(
            f"{label} ({pool}): pool map {where} file {item!r} is "
            f"already listed by pool {seen_files[item]!r}")
    seen_files[item] = pool


def load_pool_map(usage_dir: "str | Path | None" = None) -> dict:
    """The cell-to-pool map: packaged default, dotfile override replaces it."""
    data = _validate_pool_map(_loads_pool_map(_packaged_pools_text()),
                              where="packaged")
    if usage_dir is not None:
        override = Path(usage_dir) / _LOCAL_OVERRIDE
        if override.is_file():
            with open(override, encoding="utf-8") as handle:
                data = _validate_pool_map(
                    json.load(handle, object_pairs_hook=_dup_hook),
                    where=str(override))
    return data


def parse_time(value) -> "datetime | None":
    """ISO Z string or epoch seconds -> aware UTC datetime, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _iso_z(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_us(moment: datetime) -> str:
    """UTC ISO with MICROSECONDS and a Z suffix (in-memory view precision)."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def pool_for_file(pool_map: dict, filename: str, provider) -> "dict | None":
    """Which pool a usage file belongs to, by filename then provider."""
    for pool in pool_map["pools"]:
        if filename in (pool.get("files") or []):
            return pool
    if isinstance(provider, str):
        for pool in pool_map["pools"]:
            if provider in (pool.get("providers") or []):
                return pool
    return None


def read_document(path: Path) -> "dict | None":
    """One usage file as a dict, or None when unreadable."""
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def windows_from_file(path: Path) -> "tuple | None":
    """[(window, used_pct, resets_iso)] for one pool file, None if unreadable.

    Two live shapes: ``windows{name:{used_percentage, resets_at}}`` and the
    google ``quota{name:{remaining_fraction, reset_time}}`` block, where
    used% = 100 * (1 - remaining_fraction). Unknown shapes are ignored
    (None), never zeroed.
    """
    return _windows_from_document(read_document(path))


def plan_from_document(document: dict) -> "str | None":
    """The plan name already supplied by the producer, or unknown."""
    for key in ("plan", "plan_type", "plan_tier", "tier"):
        value = document.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _windows_from_document(document: "dict | None", *,
                           raw_strings: bool = False) -> "tuple | None":
    if document is None:
        return None
    read_at = parse_time(document.get("read_at"))
    if read_at is None:
        return None
    if raw_strings:
        # Card #2126 in-memory view: carry the source's own strings
        # verbatim (microseconds preserved); non-string stamps (epoch
        # numbers) normalise to microsecond ISO. Disk mode keeps the
        # historic seconds-truncated _iso_z rendering byte-identically.
        raw_read = document.get("read_at")
        read_iso = raw_read if isinstance(raw_read, str) else _iso_us(read_at)
    else:
        read_iso = _iso_z(read_at)

    def _resets_iso(raw_value):
        parsed = parse_time(raw_value)
        if raw_strings:
            if isinstance(raw_value, str) and parsed is not None:
                return raw_value
            return _iso_us(parsed) if parsed is not None else None
        return _iso_z(parsed) if parsed is not None else None

    windows = document.get("windows")
    quota = document.get("quota")
    rows: list[tuple] = []
    if isinstance(windows, dict):
        for name, entry in windows.items():
            if not isinstance(entry, dict):
                continue
            raw_used = entry.get("used_percentage")
            if (isinstance(raw_used, bool)
                    or not isinstance(raw_used, (int, float))):
                continue
            used = _finite_number(raw_used)
            # Card #2126 finding B: a percentage outside 0..100 is not a
            # usable value — the window is skipped (never ok), exactly
            # like a missing or non-finite one, in disk and staged mode.
            if used is None or not 0.0 <= used <= 100.0:
                continue
            rows.append((str(name), used,
                         _resets_iso(entry.get("resets_at")),
                         read_iso,
                         document.get("provider"), document.get("source")))
    elif isinstance(quota, dict):
        for name, entry in quota.items():
            if not isinstance(entry, dict):
                continue
            raw_remaining = entry.get("remaining_fraction")
            if (isinstance(raw_remaining, bool)
                    or not isinstance(raw_remaining, (int, float))):
                continue
            remaining = _finite_number(raw_remaining)
            # A fraction outside 0..1 is not a usable value; the derived
            # used% must also be finite (1e308 derives -Infinity). Google
            # gives a hair above 1 for an unused window (1.0016558 seen,
            # card #2190): up to 1.01 that is 0% used, not a bad reading.
            if remaining is None or not 0.0 <= remaining <= 1.01:
                continue
            try:
                used = 100.0 * (1.0 - min(remaining, 1.0))
            except (OverflowError, ValueError):
                continue
            if not math.isfinite(used):
                continue
            rows.append((str(name), used,
                         _resets_iso(entry.get("reset_time")),
                         read_iso,
                         document.get("provider"), document.get("source")))
    else:
        return None
    return rows


def _pool_files(usage_dir: Path) -> list:
    """Pool files only: dotfiles (burn snapshot, local override) never pools."""
    try:
        entries = sorted(usage_dir.glob("*.json"))
    except OSError:
        return []
    return [p for p in entries if p.name != "grok-billing.json" and not p.name.startswith(".") and p.is_file()]


def _safe_stale_hours(raw) -> float:
    """A floatable map-default staleness threshold.

    Card #2126 A6: a huge int (``10**400``) whose ``float()`` overflows
    degrades to always-STALE (never a traceback). Only the map-level
    default flows through here; per-pool thresholds stay exact in the
    row (see ``_producer_fields``).
    """
    try:
        stale_h = float(raw)
    except (OverflowError, ValueError, TypeError):
        return float("-inf")
    if isinstance(stale_h, float) and not math.isfinite(stale_h):
        return float("-inf")
    return stale_h


def _threshold_exceeded(age_h: float, shown) -> bool:
    """True when the reading outlives its threshold — or has none.

    Card #2126 A6: an unrepresentable threshold (None, or a huge int
    whose ``float()`` overflows) conservatively reads STALE, never a
    traceback.
    """
    if shown is None:
        return True
    try:
        return age_h > float(shown)
    except (OverflowError, ValueError, TypeError, ArithmeticError):
        return True


def _producer_fields(pool: dict, default_stale_h: float) -> dict:
    producer = pool.get("producer")
    raw = pool.get("stale_after_hours", default_stale_h)
    # The row carries the EXACT configured threshold (a huge int is
    # exact and JSON-safe); an unrepresentable one (NaN/inf, garbage)
    # carries null and derives STALE via _threshold_exceeded.
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        shown = None
    else:
        try:
            finite = math.isfinite(float(raw))
        except (OverflowError, ValueError, ArithmeticError):
            shown = raw if isinstance(raw, int) else None
        else:
            shown = raw if finite else None
    stale_h = shown
    return {
        "producer": producer,
        "producer_live": pool.get("producer_live", bool(producer)),
        "cadence": pool.get("cadence"),
        "stale_after_hours": stale_h,
    }


def collect_rows(*, usage_dir=None, pool_map, now: "datetime | None" = None,
                 snapshot: "dict | None" = None, documents=None,
                 xai_key_map_info=None) -> list:
    """One row per pool+window in map order; missing pools keep a row.

    Two modes. Disk mode (``documents`` None, the historic default) reads
    the usage dir exactly as before — byte-identical behaviour. Staged
    in-memory mode (card #2126: ``documents`` maps filename to the parsed
    dict, or None for absent/strict-invalid files) performs ZERO
    filesystem reads: ``usage_dir`` may be None and is never touched, the
    xAI attribution map comes from ``xai_key_map_info`` (a
    ``(state, parsed)`` pair as spend_windows documents; None means the
    map file was absent), and the generic pool branch carries the source's
    own read_at/resets_at strings verbatim (microseconds preserved; the
    grok and xAI branches already did). In-memory rows are otherwise
    derived by the same code as disk rows.
    """
    in_memory = documents is not None
    if in_memory and xai_key_map_info is None:
        xai_key_map_info = ("absent", None)
    moment = now or datetime.now(timezone.utc)
    # Card #2126 A6: an overflowing map default degrades to
    # always-STALE (never an OverflowError traceback), matching show.
    default_stale_h = _safe_stale_hours(
        pool_map.get("stale_after_hours", 6))
    prev_map = (snapshot or {}).get("readings")
    if not isinstance(prev_map, dict):
        prev_map = {}
    newest_by_pool: dict = {}
    for key, reading in prev_map.items():
        if not isinstance(reading, dict):
            continue
        previous_at = parse_time(reading.get("read_at"))
        name = key.partition("\x00")[0]
        if previous_at is not None and (
            name not in newest_by_pool or previous_at > newest_by_pool[name][0]
        ):
            newest_by_pool[name] = previous_at, reading
    if in_memory:
        names = sorted(documents)
    else:
        names = [p.name for p in _pool_files(Path(usage_dir))]
    seen: dict = {}
    for name in names:
        if in_memory:
            document = documents[name]
            path = None
        else:
            path = Path(usage_dir) / name
            document = read_document(path)
        if document is None:
            continue
        pool = pool_for_file(pool_map, name, document.get("provider"))
        if pool is None:
            continue
        producer = _producer_fields(pool, default_stale_h)
        metered = {}
        grok = name == "grok.json" and document.get("provider") == "grok"
        if grok:
            windows = document.get("windows")
            if not isinstance(windows, dict):
                continue
            parsed = []
            for name in ("weekly", "additional", "balance"):
                fields = windows.get(name, {})
                if not isinstance(fields, dict):
                    continue
                raw_used = fields.get("used_percentage")
                # Finding B: a non-finite or out-of-range percent keeps
                # the window out, exactly like the generic branch.
                if raw_used is not None:
                    checked = _finite_number(raw_used)
                    if checked is None or not 0.0 <= checked <= 100.0:
                        continue
                parsed.append((name, raw_used, fields.get("resets_at"),
                               document.get("read_at"), "grok",
                               "billing export"))
        elif document.get("provider") == "xai-api":
            from swarph_cli.usage.xai import spend_windows
            if in_memory:
                metered = spend_windows(None, document,
                                        pool.get("cells") or [],
                                        key_map=xai_key_map_info)
            else:
                metered = spend_windows(Path(usage_dir), document,
                                        pool.get("cells") or [])
            parsed = [(window, None, document["windows"][window].get("resets_at"),
                       document["read_at"], document["provider"], document.get("source"))
                      for window in metered]
        else:
            parsed = _windows_from_document(document, raw_strings=in_memory)
        if not parsed:
            continue
        plan = plan_from_document(document)
        previous_at, previous = newest_by_pool.get(pool["pool"], (None, {}))
        previous_plan = plan_from_document(previous)
        for window, used, resets_iso, read_iso, _prov, source in parsed:
            key = (pool["pool"], window)
            if key in seen:
                continue
            read_at = parse_time(read_iso)
            plan_changed = plan is not None and previous_plan is not None and (
                plan != previous_plan
                or (read_at == previous_at and bool(previous.get("plan_changed")))
            )
            resets_at = parse_time(resets_iso)
            age_h = (moment - read_at).total_seconds() / 3600.0 if read_at else None
            # A reading stamped in the future (negative age) is skew, not
            # current data: never fresh, whatever the cadence says.
            stale = (age_h is None or age_h < 0
                     or _threshold_exceeded(age_h,
                                            producer["stale_after_hours"]))
            resets_in_h = ((resets_at - moment).total_seconds() / 3600.0
                           if resets_at else None)
            row = {
                "pool": pool["pool"],
                "window": window,
                "cells": list(pool.get("cells") or []),
                "source": source,
                **producer,
                "plan": plan,
                "plan_changed": plan_changed,
                "used_pct": used,
                "resets_at": resets_iso,
                "resets_in_h": resets_in_h,
                "read_at": read_iso,
                "age_h": age_h,
                "stale": stale,
                "status": STATUS_STALE if stale else STATUS_OK,
                "burn_per_h": None,
                # Burn withheld: the window apparently reset (or the two
                # readings are incomparable). Blank burn, never negative.
                "reset": False,
            }
            if grok:
                reason = ("producer error" if document.get("reason") == "producer error" else
                          "reading older than 2 hours" if age_h is not None and age_h > 2 else
                          "future timestamp" if age_h is not None and age_h < 0 else None)
                if reason:
                    row.update(stale=True, status=STATUS_STALE, reason=reason)
                details = windows.get(window, {})
                row.update({name: details[name] for name in (
                    "products", "spent_usd", "limit_usd", "balance_usd", "state", "reached"
                ) if name in details})
            elif metered:
                row.update(metered[window])
            elif not plan_changed:
                prev = prev_map.get(f"{pool['pool']}\x00{window}")
                if isinstance(prev, dict) and plan_from_document(prev) == plan:
                    prev_read = parse_time(prev.get("read_at"))
                    prev_used = prev.get("used_percentage")
                    if (prev_read is not None and read_at is not None
                            and read_at == prev_read):
                        # Identical re-read: carry the last burn (and reset
                        # marker) forward instead of recomputing against
                        # ourselves. save_snapshot keeps this same reading,
                        # so the figure is stable across re-shows.
                        carried = prev.get("burn_per_h")
                        if (isinstance(carried, (int, float))
                                and not isinstance(carried, bool)):
                            row["burn_per_h"] = float(carried)
                        row["reset"] = bool(prev.get("reset"))
                    elif (prev_read is not None and read_at is not None
                            and read_at > prev_read
                            and isinstance(prev_used, (int, float))
                            and not isinstance(prev_used, bool)
                            and isinstance(used, (int, float))
                            and not isinstance(used, bool)):
                        delta_h = ((read_at - prev_read).total_seconds()
                                   / 3600.0)
                        if delta_h > 0:
                            prev_source = prev.get("source")
                            prev_resets = prev.get("resets_at")
                            # A source change onto a value is a reset,
                            # including null -> value (the snapshot named
                            # no source). A value -> null change is not
                            # itself a reset. A used rise with an unchanged
                            # resets_at, or with resets_at null on the
                            # readings being compared, keeps the burn.
                            # Limit that remains: a rise right after a reset, with no resets_at to compare, cannot be told apart from ordinary burn.
                            if source is not None and prev_source != source:
                                # Different cells/sources feed this pool now:
                                # mixing them into one rate would mislead.
                                row["reset"] = True
                            elif (prev_resets is not None
                                    and resets_iso is not None
                                    and prev_resets != resets_iso):
                                # The window boundary moved: fresh period.
                                row["reset"] = True
                            elif used < float(prev_used):
                                # Usage only falls when the window reset.
                                row["reset"] = True
                            else:
                                try:
                                    burn = ((float(used) - float(prev_used))
                                            / delta_h)
                                except (OverflowError, ValueError):
                                    burn = None
                                if burn is not None and math.isfinite(burn):
                                    row["burn_per_h"] = burn
            seen[key] = row
    rows = [seen[k] for k in sorted(seen)]
    matched_pools = {pool for pool, _window in seen}
    for pool in pool_map["pools"]:
        if pool["pool"] not in matched_pools:
            rows.append({
                "pool": pool["pool"],
                "window": None,
                "cells": list(pool.get("cells") or []),
                "source": None,
                **_producer_fields(pool, default_stale_h),
                "plan": None,
                "plan_changed": False,
                "used_pct": None,
                "resets_at": None,
                "resets_in_h": None,
                "read_at": None,
                "age_h": None,
                "stale": False,
                "status": STATUS_MISSING,
                "burn_per_h": None,
                "reset": False,
            })
    order = [p["pool"] for p in pool_map["pools"]]
    rows.sort(key=lambda r: (order.index(r["pool"])
                             if r["pool"] in order else len(order),
                             r["window"] or ""))
    return rows


def load_snapshot(usage_dir: Path) -> dict:
    """Last-seen readings for burn/hr. Missing or corrupt -> empty."""
    try:
        with open(Path(usage_dir) / SNAPSHOT_NAME, encoding="utf-8") as h:
            data = json.load(h)
    except (OSError, ValueError):
        return {"readings": {}}
    if not isinstance(data, dict) or not isinstance(data.get("readings"), dict):
        return {"readings": {}}
    return data


def save_snapshot(usage_dir: Path, rows: list, snapshot: dict) -> None:
    """Merge the current readings in. Never raises: burn is advisory.

    The snapshot only advances on a strictly NEWER reading (different,
    later ``read_at``): an identical re-read keeps the older distinct
    entry — with its source, resets_at and last computed burn — so a
    second show carries the same burn instead of blanking it. A
    regressed (older) file never moves the snapshot backwards either.
    """
    try:
        prior = snapshot.get("readings")
        readings = dict(prior) if isinstance(prior, dict) else {}
        for row in rows:
            if row["status"] == STATUS_MISSING or row["read_at"] is None or row["used_pct"] is None:
                continue
            key = f"{row['pool']}\x00{row['window']}"
            old = readings.get(key)
            current_read = parse_time(row["read_at"])
            if isinstance(old, dict) and current_read is not None:
                old_read = parse_time(old.get("read_at"))
                if old_read is not None and current_read <= old_read:
                    continue
            readings[key] = {
                "used_percentage": row["used_pct"],
                "read_at": row["read_at"],
                "source": row["source"],
                "plan": row.get("plan"),
                "plan_changed": bool(row.get("plan_changed")),
                "resets_at": row["resets_at"],
                "burn_per_h": row["burn_per_h"],
                "reset": bool(row.get("reset")),
            }
        target_dir = Path(usage_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / SNAPSHOT_NAME
        tmp = target.with_name(SNAPSHOT_NAME + ".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"readings": readings}, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, target)
    except OSError:
        pass


def _fmt_pct(used) -> str:
    return "—" if used is None else f"{used:.1f}%"


def _fmt_resets(row) -> tuple:
    if row["resets_at"] is None:
        return "—", "—"
    utc = row["resets_at"].replace("T", " ").removesuffix("Z") + "Z"
    hours = row["resets_in_h"]
    if hours is None:
        return utc, "—"
    if hours >= 0:
        return utc, f"in {hours:.1f}h"
    return utc, f"{-hours:.1f}h ago"


def _fmt_age(age_h) -> str:
    if age_h is None:
        return "—"
    if age_h < 0:
        return "future?"
    if age_h < 1:
        return f"{age_h * 60:.0f}m"
    if age_h < 48:
        return f"{age_h:.1f}h"
    return f"{age_h / 24:.1f}d"


def _fmt_burn(burn) -> str:
    return "" if burn is None else f"{burn:+.2f}%/h"


def _fmt_usd(value) -> str:
    return "unavailable" if value is None else f"${value:.6f}".rstrip("0").rstrip(".")


def render_table(rows: list) -> str:
    """The one pools table: pool, used %, resets, age, burn/h, note."""
    widths = {"pool": 4, "window": 6, "used": 5, "resets": 6, "in": 2,
              "age": 3, "burn": 6, "note": 4, "plan": 4, "producer": 8}
    body = []
    for row in rows:
        resets_utc, in_h = _fmt_resets(row)
        note = ""
        if row["status"] == STATUS_MISSING:
            note = "missing"
        else:
            parts = []
            if row.get("reset"):
                parts.append("RESET")
            if row["stale"]:
                parts.append("STALE")
            if row.get("plan_changed"):
                parts.append("PLAN-CHANGED")
            note = "+".join(parts)
            if row.get("reason"):
                note += ": " + row["reason"]
        if "spent_usd" in row:
            note += f" spend {_fmt_usd(row['spent_usd'])} / {_fmt_usd(row['limit_usd'])}; {row['state']}; reached={row['reached']}"
        if "balance_usd" in row:
            note += f" balance {_fmt_usd(row['balance_usd'])}"
        if row.get("products"):
            note += " " + ", ".join(f"{p['product']} {_fmt_pct(p['usagePercent'])}" for p in row["products"])
        if "usage_value_usd" in row:
            note += (" " if note else "") + f"usage value {_fmt_usd(row['usage_value_usd'])}"
            if row.get("spend_usd"):
                note += f"; charged {_fmt_usd(row['spend_usd'])}"
            note += (
                f"; attributed {_fmt_usd(row['attributed_usd'])}; "
                f"unattributed {_fmt_usd(row['unattributed_usd'])}; balance {_fmt_usd(row['remaining_usd'])}"
            )
            if row.get("unattributed_flag"):
                note += " UNATTRIBUTED"
        producer = row.get("producer") or ""
        if row.get("producer_live", bool(producer)):
            if row.get("cadence"):
                producer += f" ({row['cadence']})"
        else:
            producer = f"{producer} — NO LIVE PRODUCER" if producer else "NO LIVE PRODUCER"
        cells = {
            "pool": row["pool"],
            "window": row["window"] or "—",
            "used": _fmt_pct(row["used_pct"]),
            "resets": resets_utc,
            "in": in_h,
            "age": _fmt_age(row["age_h"]),
            "burn": _fmt_burn(row["burn_per_h"]),
            "note": note,
            "plan": row.get("plan") or "unknown",
            "producer": producer,
        }
        body.append(cells)
        for key, value in cells.items():
            widths[key] = max(widths[key], len(value))
    header = (f"{'pool':<{widths['pool']}}  {'window':<{widths['window']}}  "
              f"{'used':>{widths['used']}}  {'resets (UTC)':<{widths['resets']}}  "
              f"{'in':<{widths['in']}}  {'age':<{widths['age']}}  "
              f"{'burn/h':<{widths['burn']}}  {'note':<{widths['note']}}  "
              f"{'plan':<{widths['plan']}}  {'producer':<{widths['producer']}}")
    lines = [header, "-" * len(header)]
    for cells in body:
        lines.append(
            f"{cells['pool']:<{widths['pool']}}  "
            f"{cells['window']:<{widths['window']}}  "
            f"{cells['used']:>{widths['used']}}  "
            f"{cells['resets']:<{widths['resets']}}  "
            f"{cells['in']:<{widths['in']}}  "
            f"{cells['age']:<{widths['age']}}  "
            f"{cells['burn']:<{widths['burn']}}  "
            f"{cells['note']:<{widths['note']}}  "
            f"{cells['plan']:<{widths['plan']}}  "
            f"{cells['producer']:<{widths['producer']}}".rstrip())
    for row in rows:
        if row["window"] != "day" or "top_keys" not in row:
            continue
        lines.append(f"{row['pool']} — top API key IDs today (UTC):")
        if not row["key_attribution_available"]:
            lines.append("  key attribution unavailable")
        for key in row["top_keys"]:
            if str(key["key_id"]).lower() == "00000000-0000-0000-0000-000000000000":
                shown, owner = "no API key (subscription/CLI)", ""
            else:
                shown, owner = key["key_id"], key["cell"] or "unmapped"
            lines.append(f"  {shown}  {_fmt_usd(key['spend_usd'])}  {owner}".rstrip())
        if row["key_attribution_available"] and not row["top_keys"]:
            lines.append("  no key spend")
    return "\n".join(lines) + "\n"


def _assert_json_safe(rows: list) -> None:
    """Refuse a non-finite derived value before any JSON emission.

    Card #2126 finding B: derivation must never produce NaN/Infinity;
    if one slips through, the emission refuses (ValueError, mapped to
    rc 2 on the generation path) instead of writing an Infinity/NaN
    token or tracing back out of ``json.dumps``.
    """
    def _bad(value) -> bool:
        return (isinstance(value, float) and not math.isfinite(value))

    for row in rows:
        if not isinstance(row, dict):
            continue
        for key, value in row.items():
            if _bad(value):
                raise ValueError(
                    f"usage row {row.get('pool')!r} window "
                    f"{row.get('window')!r} field {key!r} is "
                    f"non-finite; refusing JSON emission")
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and any(
                            _bad(item_value)
                            for item_value in item.values()):
                        raise ValueError(
                            f"usage row {row.get('pool')!r} window "
                            f"{row.get('window')!r} field {key!r} holds "
                            f"a non-finite value; refusing JSON emission")


def rows_to_json(rows: list) -> dict:
    """The same rows as JSON: rounded floats, no formatting loss of meaning."""
    _assert_json_safe(rows)
    out = []
    for row in rows:
        out.append({
            "pool": row["pool"],
            "window": row["window"],
            "cells": row["cells"],
            "source": row["source"],
            "producer": row.get("producer"),
            "producer_live": bool(row.get("producer_live")),
            "cadence": row.get("cadence"),
            "stale_after_hours": row.get("stale_after_hours"),
            "plan": row.get("plan"),
            "plan_changed": bool(row.get("plan_changed")),
            "used_pct": row["used_pct"],
            "resets_at": row["resets_at"],
            "resets_in_h": (None if row["resets_in_h"] is None
                            else round(row["resets_in_h"], 2)),
            "read_at": row["read_at"],
            "age_h": (None if row["age_h"] is None
                      else round(row["age_h"], 2)),
            "stale": row["stale"],
            "status": row["status"],
            "burn_per_h": (None if row["burn_per_h"] is None
                           else round(row["burn_per_h"], 4)),
            "reset": bool(row.get("reset")),
        })
        out[-1].update({name: row[name] for name in (
            "products", "spent_usd", "limit_usd", "balance_usd", "state", "reached", "reason",
        ) if name in row})
        if "spend_usd" in row:
            out[-1].update({name: row[name] for name in (
                "usage_value_usd", "spend_usd", "remaining_usd", "attributed_usd",
                "unattributed_usd", "unattributed_flag",
                "key_attribution_available", "top_keys",
            )})
    return {"rows": out}
