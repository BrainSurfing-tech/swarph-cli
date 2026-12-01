"""Read v1's candidate names, and admit an oldest-first private review batch."""
from datetime import datetime
from decimal import Decimal
import json
import os
import re
import stat

from swarph_cli.bench.backends import _invalid_json, _unique_pairs
from .hipposeek_pairs import pair_candidate
from .store import Refused

TOKEN_CAP = 820_000
CALL_CAP = 100
USD_CAP = Decimal("0.40")
_PROPOSAL = re.compile(r"proposal-([0-9]{8})\Z")
_MAX_PROPOSAL_BYTES = 8 << 20


def _read_proposal(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        raise Refused("v1 proposal must be a regular file in a real proposal directory")
    if os.open in os.supports_dir_fd:
        folder = os.open(path.parent, flags | getattr(os, "O_DIRECTORY", 0))
        try:
            fd = os.open(path.name, flags, dir_fd=folder)
        finally:
            os.close(folder)
    else:
        fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_PROPOSAL_BYTES:
            raise Refused("v1 proposal must be a bounded regular file")
        raw = stream.read(_MAX_PROPOSAL_BYTES + 1)
        after = os.fstat(stream.fileno())
    if len(raw) != before.st_size or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
        raise Refused("v1 proposal changed while reading")
    return json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_json)


def candidates(root, seeded, files, origins):
    if root.is_symlink() or not root.is_dir():
        raise Refused("v1 proposal root must be a real directory")
    nights = sorted(child for child in root.iterdir() if _PROPOSAL.fullmatch(child.name))
    if not nights:
        raise Refused("v1 proposal root has no dated proposals")
    found = {}
    hashes = {name: info["sha256"] for name, info in files.items()}
    for folder in nights[-1:] if seeded else nights:
        day = datetime.strptime(folder.name[9:], "%Y%m%d").date().isoformat()
        data = _read_proposal(folder / "proposal.json")
        if not isinstance(data, dict) or not isinstance(data.get("merges"), list):
            raise Refused("v1 proposal has no merge-candidate list")
        for merge in data["merges"]:
            names = merge.get("files") if isinstance(merge, dict) else None
            if (not isinstance(names, list) or len(names) != 2 or any(
                    not isinstance(name, str) or not name.endswith(".md") or name == ".md"
                    or chr(0) in name or any(ch in name for ch in "/\\:") for name in names)
                    or names[0] == names[1]):
                raise Refused("v1 candidate requires two distinct Markdown basenames")
            pair = pair_candidate(sorted(names), hashes, origins, "duplicate")
            found.setdefault(pair["id"], (pair, day))
    return found


def refresh(ledger, new, backlog, found, files):
    """Keep earlier feed candidates eligible if the same sealed bytes still exist."""
    for pair in new:
        pair["v1_feed"] = True
        pair["first_seen"] = found[pair["id"]][1]
    for pair in ledger.values():
        if pair.get("v1_feed"):
            pair["current"] = all(name in files and files[name]["sha256"] == digest
                                  for name, digest in pair["hashes"].items())
            pair["stale"] = not pair["current"]
    new.sort(key=lambda pair: (pair["first_seen"], pair["id"]))
    backlog.sort(key=lambda pair: (pair["first_seen"], pair["id"]))
    return [pair for pair in backlog if pair.get("v1_feed") and pair["current"]
            and not pair.get("judge_attempted")]


def fit_batch(tasks, backend, model, system, token_cap, call_cap):
    """Find the oldest prefix with room for one attempt each; retries share the same caps."""
    tokens = 0
    cost = Decimal(0)
    count = 0
    for task in tasks[:call_cap]:
        attempt = backend.bounded_attempt(model, task["prompt"], system)
        units = attempt.input_limit + attempt.output_limit
        usd = attempt.cost(attempt.input_limit, attempt.output_limit)
        if tokens + units > token_cap or cost + usd > USD_CAP:
            break
        tokens += units
        cost += usd
        count += 1
    return count, min(token_cap, tokens * 3), min(call_cap, count * 3)
