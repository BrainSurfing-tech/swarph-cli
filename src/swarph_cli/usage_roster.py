"""Card #1955 — feed swarph usage pools into the gateway roster.

Planning half of ``swarph usage sync``'s pool-to-roster push (the command
layer in ``commands/usage.py`` performs the PUTs). For each pool with a
usable reading FRESH by its own ``stale_after_hours`` at sync time, plan
one roster PUT per cell::

    PUT {gateway}/roster/{peer}
    {"quota_used_pct": <pool headline>,
     "quota_as_of": <the reading's read_at>,
     "quota_windows": [{"used_pct", "resets_at", "as_of", "stale_after_hours"}]}

Headline: the pool table shows one row per pool+window, so the single
scalar the roster needs is the tightest window — the MAXIMUM used_pct
across the pool's fresh percentage windows (the binding constraint, the
same window the gateway's runway rank treats as tightest).

``quota_as_of`` is the headline window's own ``read_at``; every window
entry carries its own ``read_at`` as ``as_of`` (identical in the normal
one-file-per-pool case) plus the pool's resolved ``stale_after_hours``
cadence, which the gateway enforces with its 48h cap.

Peer mapping comes ONLY from each pool's own ``cells`` list — never
guessed, never from provider names. A pool whose files yield no percentage
windows (spend-only), that is stale by its own cadence, missing, or
malformed gets ZERO writes and one skip entry; other pools still sync.
"""

from __future__ import annotations

import math
from pathlib import Path

from swarph_cli.usage import collect_rows

_MISSING = "missing"
_MALFORMED = "malformed"


def _read_files(usage_dir: Path, files: list) -> dict:
    """{filename: document | "missing" | "malformed"} for one pool's files."""
    from swarph_cli.usage import read_document

    out = {}
    for name in files:
        path = Path(usage_dir) / name
        if not path.is_file():
            out[name] = _MISSING
            continue
        document = read_document(path)
        out[name] = document if isinstance(document, dict) else _MALFORMED
    return out


def _finite_pct(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def plan_roster_writes(*, usage_dir, pool_map, now) -> tuple:
    """Plan the pool-to-roster push. Returns (writes, skips).

    ``writes`` is [{peer, pool, body}] with body the exact PUT payload;
    ``skips`` is [{pool, reason}], one entry per pool that yields nothing.
    Pure: no network, no token, no clock reads (``now`` is passed in).
    """
    usage_dir = Path(usage_dir)
    rows = collect_rows(usage_dir=usage_dir, pool_map=pool_map, now=now,
                        snapshot={"readings": {}})
    writes: list = []
    skips: list = []
    for pool in pool_map.get("pools", []):
        name = pool.get("pool")
        cells = [c for c in (pool.get("cells") or []) if isinstance(c, str)]
        if not cells:
            skips.append({"pool": name, "reason": "no cells mapped"})
            continue
        fresh = [r for r in rows
                 if r.get("pool") == name
                 and r.get("status") == "ok"
                 and _finite_pct(r.get("used_pct"))
                 and r.get("read_at")
                 and r.get("resets_at")]
        if fresh:
            headline = max(fresh, key=lambda r: float(r["used_pct"]))
            windows = [{
                "used_pct": float(r["used_pct"]),
                "resets_at": r["resets_at"],
                "as_of": r["read_at"],
                "stale_after_hours": float(r.get("stale_after_hours")),
            } for r in sorted(fresh, key=lambda r: str(r.get("window")))]
            body = {
                "quota_used_pct": float(headline["used_pct"]),
                "quota_as_of": headline["read_at"],
                "quota_windows": windows,
            }
            for peer in cells:
                writes.append({"peer": peer, "pool": name, "body": body})
            continue
        # No fresh percentage window: name exactly why, then move on —
        # other pools still sync.
        docs = _read_files(usage_dir, pool.get("files") or [])
        stated = [d for d in docs.values() if isinstance(d, dict)]
        aged = [r for r in rows
                if r.get("pool") == name and _finite_pct(r.get("used_pct"))]
        if aged:
            oldest = max(float(r.get("age_h") or 0.0) for r in aged
                         if isinstance(r.get("age_h"), (int, float)))
            stale_after = aged[0].get("stale_after_hours")
            skips.append({
                "pool": name,
                "reason": (f"stale by own cadence "
                           f"(age {oldest:.1f}h > stale_after_hours "
                           f"{stale_after}h)"),
            })
        elif stated:
            skips.append({"pool": name,
                          "reason": "no percentage windows in pool files"})
        elif any(d == _MALFORMED for d in docs.values()):
            skips.append({"pool": name, "reason": "malformed JSON in pool file"})
        else:
            skips.append({"pool": name, "reason": "missing pool file"})
    return writes, skips
