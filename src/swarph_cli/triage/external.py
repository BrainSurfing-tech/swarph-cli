"""Strict, bounded JSONL intake for already-classified external sensor records."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from swarph_cli.redact import redact_text_forced

from .sensor import ORGAN_SECURITY, ORGAN_STUCK

MAX_BYTES = 1024 * 1024
FIELDS = {"source_organ", "type", "confidence", "owner_hint", "item_id", "evidence"}
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
COMPONENT = re.compile(r"[A-Za-z0-9_.-]+")


def _read(path):
    if path == "-":
        return sys.stdin.buffer.read(MAX_BYTES + 1)
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise ValueError("safe file open unavailable; use stdin")
    p = Path(path)
    if not p.name or ".." in p.parts:
        raise ValueError("invalid input path")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(p.anchor or ".", flags | os.O_DIRECTORY)
    try:
        for part in p.parts[(1 if p.anchor else 0):-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(p.name, flags | os.O_NONBLOCK, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("input must be a regular file")
            with open(fd, "rb", closefd=False) as stream:
                return stream.read(MAX_BYTES + 1)
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _identifier(value, cap):
    return isinstance(value, str) and len(value) <= cap and IDENT.fullmatch(value)


def _record(obj, owners_map):
    if not isinstance(obj, dict) or set(obj) != FIELDS:
        raise ValueError
    organ, kind, item = obj["source_organ"], obj["type"], obj["item_id"]
    hint, confidence, evidence = obj["owner_hint"], obj["confidence"], obj["evidence"]
    if not (_identifier(organ, 64) and _identifier(kind, 64) and _identifier(item, 200)):
        raise ValueError
    entry = owners_map["owners"].get(organ)
    if (organ in (ORGAN_STUCK, ORGAN_SECURITY) or not isinstance(entry, dict)
            or not _identifier(entry.get("owner"), 64)):
        raise ValueError
    if hint is not None and not _identifier(hint, 64):
        raise ValueError
    if confidence is not None and (type(confidence) not in (int, float) or not 0 <= confidence <= 1):
        raise ValueError
    threshold = owners_map.get("thresholds", {}).get(organ)
    if confidence is not None and threshold is None:
        raise ValueError
    sharp = confidence is None or confidence >= threshold
    if not isinstance(evidence, dict) or evidence.keys() - {"path", "finding_key", "line", "row_id"}:
        raise ValueError
    for k, v in evidence.items():
        if k == "path":
            if (not isinstance(v, str) or len(v) > 255 or
                    any(s in (".", "..") or not COMPONENT.fullmatch(s) for s in v.removeprefix("/").split("/"))):
                raise ValueError
        elif k == "finding_key":
            if not _identifier(v, 128):
                raise ValueError
        elif type(v) is not int or not 1 <= v <= 2**63 - 1:
            raise ValueError

    # Keep a stable dedupe token even if outbound scrubbing masks a display identifier.
    key = hashlib.sha256((organ + "\0" + item).encode("ascii")).hexdigest()
    detail = json.dumps({k: obj[k] for k in ("source_organ", "item_id", "type", "confidence", "evidence")},
                        separators=(",", ":"), sort_keys=True)
    return {"source_organ": organ, "type": redact_text_forced(kind, caller="triage.external"),
            "confidence": confidence, "sharp": sharp, "item_id": "external:" + key,
            "item_detail": "ITEM " + redact_text_forced(detail, caller="triage.external")}


def load_records(path, owners_map):
    try:
        data = _read(path)
    except (OSError, NotImplementedError):
        raise ValueError("records input unreadable or unsafe") from None
    if len(data) > MAX_BYTES:
        line = data[:MAX_BYTES].count(b"\n") + 1
        raise ValueError(f"line {line}: input exceeds 1 MiB")
    records = []
    for line, raw in enumerate(data.removesuffix(b"\n").split(b"\n") if data else (), start=1):
        try:
            obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
            records.append(_record(obj, owners_map))
        except (ValueError, RecursionError):
            raise ValueError(f"line {line}: invalid sensor record") from None
    return records
