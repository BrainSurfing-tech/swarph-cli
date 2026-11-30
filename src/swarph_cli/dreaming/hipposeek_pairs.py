"""Conservative, deterministic HippoSeek pair discovery and review state."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from itertools import combinations
import json
import re

from .store import Refused, digest


_FRONTMATTER = re.compile(r"\A---[^\S\n]*\n(?:.*?\n)?---[^\S\n]*(?:\n|\Z)", re.DOTALL)
_AMOUNT = re.compile(r"(?<![\w.+:/-])([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)([KMBT])?(?!\w|[.,]\d|[:/-])")
_CODE = re.compile(r"^(?: {4}|\t| {0,3}(?:```|~~~))", re.MULTILINE)
_NOT_EXACT = re.compile(
    r"[?<>~≈`]|\b(?:not|isn.t|wasn.t|never|except|unless|if|about|approx\w*|estimated|either|or|"
    r"could|might|possibly|"
    r"at (?:least|most)|(?:greater|higher|less|fewer|more|lower) than|up to|between|"
    r"version|release|example)\b", re.IGNORECASE,
)
_TIME_LABEL = re.compile(
    r"\b(?:fy|q|quarter|year|month|week|day|hour|in|on|since|as of|january|february|"
    r"march|april|may|june|july|august|september|october|november|december)\s*$",
    re.IGNORECASE,
)


def _normalized(text):
    body = _FRONTMATTER.sub("", text.replace("\r\n", "\n"), count=1)
    if _CODE.search(body) or "`" in body:
        return body.strip("\n")
    return "\n".join(" ".join(line.split()) for line in body.splitlines() if line.strip())


def _claim_keys(body):
    # shortcut: only a single changed amount in otherwise identical notes, expand only with labeled evidence.
    if _CODE.search(body):
        return
    for match in _AMOUNT.finditer(body):
        start, stop = match.span(1)
        line_start = body.rfind("\n", 0, start) + 1
        line_end = body.find("\n", stop)
        line = body[line_start:line_end if line_end != -1 else len(body)]
        before = body[line_start:start]
        after = body[match.end():line_end if line_end != -1 else len(body)]
        if (line.startswith(("#", "|", "[")) or re.match(r"\d+[.)] ", line) or _NOT_EXACT.search(line)
                or not re.search(r"\b\w+[a-z]\b", line, re.IGNORECASE)
                or _TIME_LABEL.search(before)
                or re.match(r"\s*(?:am|pm|utc)\b", after, re.IGNORECASE)):
            continue
        amount = Decimal(match[1].replace(",", ""))
        if not match[2] and not after.startswith("%") and 1900 <= amount <= 2099:
            continue
        yield (body[:start], body[stop:]), amount


def pair_candidate(files, hashes, origins, kind):
    pair_hashes = {name: hashes.get(name) for name in files}
    pair_origins = {name: origins.get(name) or "unknown" for name in files}
    return {
        "id": digest(json.dumps(list(pair_hashes.items()), separators=(",", ":")).encode()),
        "files": list(files),
        "hashes": pair_hashes,
        "kind": kind,
        "origins": pair_origins,
        "route_to": sorted(set(pair_origins.values()) - {"unknown"}),
    }


def discover(notes: dict[str, str], manifest: dict, origins: dict[str, str]) -> list[dict]:
    """Find matching pairs using clone-manifest byte hashes, never note-derived origins."""
    hashes = {}
    duplicates = defaultdict(list)
    claims = defaultdict(lambda: defaultdict(list))
    for name, text in sorted(notes.items()):
        try:
            hash_value = manifest["files"][name]["sha256"]
        except (KeyError, TypeError):
            raise Refused("missing HippoSeek clone hash") from None
        if not isinstance(hash_value, str) or not re.fullmatch(r"[a-f0-9]{64}", hash_value):
            raise Refused("invalid HippoSeek clone hash")
        hashes[name] = hash_value
        if body := _normalized(text):
            duplicates[body].append(name)
            for key, amount in _claim_keys(body):
                claims[key][amount].append(name)

    kinds = {files: "duplicate" for names in duplicates.values() for files in combinations(names, 2)}
    for amounts in claims.values():
        for left, right in combinations(amounts.values(), 2):
            for first in left:
                for second in right:
                    kinds.setdefault(tuple(sorted((first, second))), "contradiction")
    return [pair_candidate(files, hashes, origins, kind) for files, kind in sorted(kinds.items())]


_DECISIONS = ("accepted", "rejected")


def update_ledger(ledger: dict, candidates: list, decisions: dict[str, str], date: str) -> tuple[dict, list, list]:
    """Return updated state, newly proposed pairs, and oldest-first undecided pairs.

    State maps exact pair IDs to candidate metadata, first_seen, status, current,
    and (after a human decision) decided_on. Stale proposals are retained; only
    previously recorded IDs can be decided. Inputs aren't mutated.
    """
    if not isinstance(ledger, dict):
        raise Refused("invalid HippoSeek ledger")
    updated = {}
    for pair_id, entry in ledger.items():
        if (not isinstance(entry, dict) or entry.get("id") != pair_id
                or not isinstance(entry.get("first_seen"), str)
                or entry.get("status") not in ("proposed", *_DECISIONS)):
            raise Refused("invalid HippoSeek ledger entry")
        updated[pair_id] = {**entry, "current": False}
    for pair_id, choice in decisions.items():
        if pair_id not in updated or choice not in _DECISIONS:
            raise Refused("invalid HippoSeek decision")
        entry = updated[pair_id]
        if entry["status"] == "proposed":
            entry.update(status=choice, decided_on=date)
        elif entry["status"] != choice:
            raise Refused("HippoSeek decision cannot be reversed")

    new = []
    for candidate in candidates:
        pair_id = candidate["id"]
        entry = updated.get(pair_id)
        candidate = {key: candidate[key] for key in ("id", "files", "hashes", "kind", "origins", "route_to")}
        if entry is None:
            entry = updated[pair_id] = {**candidate, "first_seen": date, "status": "proposed"}
            new.append(entry)
        else:
            entry.update(candidate)
        entry["current"] = True
    backlog = sorted(
        (entry for entry in updated.values() if entry["status"] == "proposed"),
        key=lambda entry: (entry["first_seen"], entry["id"]),
    )
    return updated, new, backlog
