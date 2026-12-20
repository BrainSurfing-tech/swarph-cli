"""Card #1955 — feed swarph usage pools into the gateway roster.

Planning half of ``swarph usage sync``'s pool-to-roster push (the command
layer in ``commands/usage.py`` performs the PUTs). For each pool with a
usable reading FRESH by its own ``stale_after_hours`` at sync time, plan
one roster PUT per cell — merged to exactly ONE write per peer across
all pools (a peer in several pools gets ONE write carrying EVERY mapped
fresh window from ALL its pools; ties go to the first pool in
pool-map order)::

    PUT {gateway}/roster/{peer}
    {"quota_used_pct": <max over the merged windows>,
     "quota_as_of": <the max window's read_at>,
     "quota_windows": [{"used_pct", "resets_at", "as_of", "stale_after_hours"}]}

Headline: the pool table shows one row per pool+window, so the single
scalar the roster needs is the tightest window — the MAXIMUM used_pct
across ALL the peer's pools' fresh percentage windows (the binding
constraint, the same window the gateway's runway rank treats as
tightest). Every carried window keeps its OWN pool's ``read_at`` as
``as_of`` and its own pool's resolved ``stale_after_hours`` cadence,
which the gateway enforces with its 48h cap. A fresh window with an
unknown reset is carried with ``resets_at`` null (never dropped):
the gateway counts it as known usage. A fresh window whose reset already
passed is carried too — the gateway excludes expired resets itself.

The roster push writes as ONE service identity named ``quota-writer``
(service_push, quota fields only — never per-peer or operator
credentials); minting it is a commander step.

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


def plan_roster_writes(*, usage_dir, pool_map, now, documents=None,
                       invalid_names=(), xai_key_map_info=None) -> tuple:
    """Plan the pool-to-roster push. Returns (writes, skips).

    ``writes`` is [{peer, pool, body}] with body the exact PUT payload —
    exactly ONE write per peer across all pools: a peer listed in several
    pools gets the single merged write carrying EVERY mapped fresh window
    from ALL its pools (each window keeps its own pool's read_at as
    ``as_of`` and its own pool's ``stale_after_hours``); the headline is
    the max used_pct across those merged windows and ``quota_as_of`` is
    the max window's own read_at (first pool in pool-map order wins ties,
    here and for the ``pool`` name). Never sequential overwrites where
    the last pool wins by iteration order. ``skips`` is [{pool, reason}],
    one entry per pool that yields nothing. Pure: no network, no token,
    no clock reads (``now`` is passed in).

    Card #2126 staged mode (``documents`` given: filename to parsed dict
    or None, as collect_rows documents): rows derive from those staged
    bytes (the SAME bytes the generation bundle binds — no reload after
    the push network phase) and skip reasons derive from staged states
    (``invalid_names`` holds the filenames whose staged record is
    invalid). Disk mode (``documents`` None) reads the usage dir exactly
    as before.
    """
    in_memory = documents is not None
    invalid = set(invalid_names)
    if usage_dir is not None:
        usage_dir = Path(usage_dir)
    if in_memory:
        rows = collect_rows(usage_dir=usage_dir, pool_map=pool_map, now=now,
                            snapshot={"readings": {}}, documents=documents,
                            xai_key_map_info=xai_key_map_info)
    else:
        rows = collect_rows(usage_dir=usage_dir, pool_map=pool_map, now=now,
                            snapshot={"readings": {}})
    planned: list = []
    skips: list = []
    for pool in pool_map.get("pools", []):
        name = pool.get("pool")
        cells = [c for c in (pool.get("cells") or []) if isinstance(c, str)]
        if not cells:
            skips.append({"pool": name, "reason": "no cells mapped"})
            continue
        # A fresh window with an unknown reset (resets_at null) is
        # carried, not dropped: the gateway counts unknown-reset windows
        # as known usage. Expired-reset windows are carried too — the
        # gateway excludes them itself.
        fresh = [r for r in rows
                 if r.get("pool") == name
                 and r.get("status") == "ok"
                 and _finite_pct(r.get("used_pct"))
                 and r.get("read_at")]
        if fresh:
            windows = [{
                "used_pct": float(r["used_pct"]),
                "resets_at": r["resets_at"],
                "as_of": r["read_at"],
                "stale_after_hours": float(r.get("stale_after_hours")),
            } for r in sorted(fresh, key=lambda r: str(r.get("window")))]
            planned.append((name, cells, windows))
            continue
        # No fresh percentage window: name exactly why, then move on —
        # other pools still sync.
        if in_memory:
            docs = {}
            for filename in pool.get("files") or []:
                if filename in invalid:
                    docs[filename] = _MALFORMED
                elif isinstance(documents.get(filename), dict):
                    docs[filename] = documents[filename]
                else:
                    docs[filename] = _MISSING
        else:
            docs = _read_files(usage_dir, pool.get("files") or [])
        stated = [d for d in docs.values() if isinstance(d, dict)]
        aged = [r for r in rows
                if r.get("pool") == name and _finite_pct(r.get("used_pct"))]
        if aged:
            ages = [float(r.get("age_h")) for r in aged
                    if isinstance(r.get("age_h"), (int, float))]
            if ages and all(a < 0 for a in ages):
                skips.append({
                    "pool": name,
                    "reason": ("stale: read_at in the future (clock skew), "
                               "never fresh"),
                })
            else:
                oldest = max(ages) if ages else 0.0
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
    # One merged write per peer: EVERY mapped fresh window from ALL the
    # peer's pools rides the single PUT (pool-map order, window-name order
    # within a pool); the headline is the max across them, quota_as_of is
    # the max window's own read_at. The winning pool names the write;
    # ties keep the first pool in pool-map order (strict > to replace).
    # Dicts preserve first-seen insertion order, so output order is the
    # peer's first appearance across pools in map order.
    per_peer: dict = {}
    for name, cells, windows in planned:
        for peer in cells:
            entry = per_peer.get(peer)
            if entry is None:
                entry = per_peer[peer] = {"peer": peer, "windows": []}
            for window in windows:
                entry["windows"].append((name, window))
    writes = []
    for peer, entry in per_peer.items():
        merged = entry["windows"]
        win_name, headline = merged[0]
        for name, window in merged[1:]:
            if window["used_pct"] > headline["used_pct"]:
                win_name, headline = name, window
        writes.append({
            "peer": peer,
            "pool": win_name,
            "body": {
                "quota_used_pct": float(headline["used_pct"]),
                "quota_as_of": headline["as_of"],
                "quota_windows": [window for _name, window in merged],
            },
        })
    return writes, skips
