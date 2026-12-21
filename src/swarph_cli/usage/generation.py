"""Card #2126 — ``swarph usage sync`` commits an atomic generation record.

State is ONE SQLite database file (stdlib sqlite3 only):

- ``<usage_dir>/generations.db``: ``meta`` (schema_version, stream_id),
  ``generations`` (one row per committed generation, AUTOINCREMENT seq),
  ``generation_files`` (one row per staged file: pool files plus the
  xAI key-map input). File CONTENT (pool-file bytes) lives in BLOB
  columns, so the generation view derives rows with zero filesystem
  reads; deleting pool files after a sync never affects the view.

COMMIT (called under the ``.sync.lock`` flock with staged inputs):
allocation reads the table for the max seq; next is max+1. A corrupt
database, a violated chain, or a clock regression REFUSES (never a
silent reset). One transaction per generation: schema creation, the
generation row, all file rows, and (the first time) the stream_id meta
row; COMMIT; then ``PRAGMA wal_checkpoint(TRUNCATE)`` best-effort. The
writer runs ``journal_mode=WAL, synchronous=FULL, foreign_keys=ON,
busy_timeout=30000`` and BEGINs IMMEDIATE, so two simultaneous syncs
serialize (the second blocks up to 30s, then takes the next seq) and a
crashed transaction burns nothing (``sqlite_sequence`` is
transactional; density plus chain checks catch external DELETEs and
never silently backfill them). Post-commit failures (checkpoint,
usage-dir fsync, lock release) are stderr warnings only — after COMMIT
returns the outcome is SUCCESS, exactly one tuple, rc 0.

DIGESTS keep the v1/v2 semantics: ``content_digest`` is over raw
pool-file bytes + the map digest (identical inputs => identical
digest; files with no bytes — absent or unreadable — bind the ABSENT
arm exactly as before). ``record_digest`` is the sha256 of the
canonical JSON of the record object (``stream_id``,
``generation_id`` — which binds seq — stamps, ``prev_record_digest``,
``pool_map_digest``, ``content_digest``, the pool map, and every
file's kind/state/sha256/length/invalid_reason, never the content or
the unreadable reasons). Changing a stored ``invalid_reason`` via
UPDATE breaks ``record_digest``. ``prev_record_digest`` is
the previous committed row's ``record_digest`` (null for seq 1).
Schema version is 2; a v1-schema store refuses rc 2 unsupported (never
deployed).

BOOTSTRAP: an UNBORN store (DB absent, zero bytes, or a valid SQLite
DB with no committed history evidence at all — no meta stream row,
zero generation rows, no sqlite_sequence entry) recovers: the writer
creates the schema idempotently and commits seq 1. An
ESTABLISHED-LOST store (any history evidence with anything else
missing) refuses rc 2 forever, never resets.

RESTORE (supported procedure only): out-of-band raw replacement of
generations.db is UNSUPPORTED and can re-serve old stream:seq tuples
(consumers refuse on regression — see card #2124). The supported
procedure is ``--restore-mark`` (refuse everything while the marker
exists), install a consistent backup out of band, then
``--restore-rotate`` (verify, mint a FRESH ``current_stream_id``;
restored rows keep their ORIGINAL ids under the old stream and stay
readable; the next sync commits max+1 under the new stream).

READ VIEW: ``usage generation`` opens ``file:<db>?mode=ro`` (never
``immutable=1`` on this mutable WAL store) with ``query_only=ON`` in
ONE read transaction: full history verification plus row/file
selection is snapshot-consistent under concurrent writers natively
(WAL), so a reader holding its transaction across a writer
commit+checkpoint still sees its own snapshot. The view NEVER writes
DB/WAL content: SQLite-managed ``-shm`` creation/changes and the
creation of an EMPTY ``-wal`` are exempt (engine bookkeeping, not
writes); the reader makes no content change, no checkpoint, no
refresh/snapshot/app-lock creation, no TemporaryDirectory (in-memory
derivation from BLOBs via the ``documents=`` path). Missing or UNBORN
DB => rc 2 "no committed generation". An unreadable/corrupt DB
(``sqlite3.DatabaseError``, bad header) => rc 2, clean, no traceback.
Remote PUTs are never rolled
back: if the roster push succeeded but a later local step fails, the
rc reflects the local failure and no generation commits.

Legacy state (``generation.json``, ``generations/``, or
``generations/committed.log`` from the retired file store, with or
without ``generations.db``) is never migrated: sync AND the view
refuse rc 2 with "legacy generation store present; remove it to reset
the stream".
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import sqlite3
import sys
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

from swarph_cli.usage import parse_time, pool_for_file

#: Database schema version (stored in meta; history verification
#: requires exactly this). v2 binds invalid_reason + content_digest
#: into record_digest and carries a per-row stream_id for restores.
SCHEMA_VERSION = 2
#: The single database file under the usage dir.
DB_NAME = "generations.db"
LOCK_NAME = ".sync.lock"
#: Marker file for the supported restore procedure: while present,
#: sync/view/list all refuse rc 2 "restore pending".
RESTORE_MARKER = "generations.restore-pending"
NOW_ENV_VAR = "SWARPH_USAGE_NOW"
#: Extra view inputs beyond pool files, bundled under kind="input".
EXTRA_INPUT_NAMES = ("xai-key-map.json",)
#: Markers of the retired file store: never migrated, always refused.
LEGACY_MANIFEST_NAME = "generation.json"
LEGACY_DIRNAME = "generations"
LEGACY_LOG_NAME = "committed.log"
#: File-record shapes at every layer (bundle dicts, DB states).
FILE_STATES = ("present", "absent", "invalid", "unreadable")
FILE_KINDS = ("pool", "input")

#: Exact shapes (F4): validators reject unknown AND missing fields at
#: every level. Pool-map internals keep their own validator.
ALLOWED_KEYS = {
    "file_present": frozenset({"kind", "state", "sha256", "length",
                               "content_b64"}),
    "file_invalid": frozenset({"kind", "state", "invalid", "sha256",
                               "length", "content_b64"}),
    "file_absent": frozenset({"kind", "state"}),
    "file_unreadable": frozenset({"kind", "state", "unreadable"}),
}

_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS generations(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  generation_id TEXT NOT NULL UNIQUE,
  stream_id TEXT,
  started_at TEXT NOT NULL,
  completed_at TEXT NOT NULL,
  content_digest TEXT NOT NULL,
  record_digest TEXT NOT NULL UNIQUE,
  prev_record_digest TEXT,
  pool_map_digest TEXT NOT NULL,
  pool_map_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS generation_files(
  seq INTEGER NOT NULL REFERENCES generations(seq),
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('pool','input')),
  state TEXT NOT NULL CHECK(state IN
    ('present','absent','invalid','unreadable')),
  sha256 TEXT,
  length INTEGER,
  content BLOB,
  invalid_reason TEXT,
  PRIMARY KEY(seq, kind, name)
);
"""


class GenerationError(Exception):
    """Any generation failure; the command layer maps it to rc 2."""


class CorruptStateError(GenerationError):
    """Corrupt state refuses a reset: caller returns rc 2, writes nothing."""


class ClockRegressionError(CorruptStateError):
    """The clock moved backwards: caller returns rc 2, writes nothing."""


class CommitFailedError(GenerationError):
    """Staging or commit I/O failed: caller returns rc 1, writes nothing."""


# ── clock ────────────────────────────────────────────────────────────────

def _parse_iso(raw: str) -> "datetime | None":
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def now() -> datetime:
    """Real UTC now; ``SWARPH_USAGE_NOW`` ISO override (tests, documented)."""
    raw = os.environ.get(NOW_ENV_VAR)
    if raw:
        parsed = _parse_iso(raw)
        if parsed is not None:
            return parsed
    return datetime.now(timezone.utc)


def iso_us(moment: datetime) -> str:
    """UTC ISO with MICROSECONDS and a Z suffix (row stamps)."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ── file set / digests ───────────────────────────────────────────────────

def file_set(pool_map: dict) -> list:
    """Sorted union of every filename in every pool's ``files`` list."""
    names = set()
    pools = pool_map.get("pools") if isinstance(pool_map, dict) else None
    if isinstance(pools, list):
        for pool in pools:
            if not isinstance(pool, dict):
                continue
            files = pool.get("files")
            if isinstance(files, list):
                for name in files:
                    if isinstance(name, str):
                        names.add(name)
    return sorted(names)


def pool_map_digest(pool_map: dict) -> str:
    """sha256 hex of the canonical JSON of the loaded pool map."""
    canonical = json.dumps(pool_map, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_digest(filenames: list, blobs: dict, map_digest: str) -> str:
    """The bundle content digest over raw file bytes + the map digest.

    v1 semantics, kept exactly: identical inputs => identical digest.
    ``blobs`` maps filename to raw bytes (None = absent or unreadable:
    a file with no bytes binds the ABSENT arm either way, so an
    unreadable pool file is stable across retries). Invalid files
    still bind their bytes here (their rows read as absent elsewhere).
    """
    parts = []
    for name in filenames:
        raw = blobs.get(name)
        if raw is None:
            parts.append(f"{name}\nABSENT\n0\n")
        else:
            parts.append(f"{name}\n{hashlib.sha256(raw).hexdigest()}\n{len(raw)}\n")
    parts.append(f"pool_map\n{map_digest}\n")
    return hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()


def _canonical(record: dict) -> str:
    """Canonical JSON: sorted keys, compact separators (digests)."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def _record_body(*, stream_id: str, generation_id: str, started_at: str,
                 completed_at: str, prev_record_digest, pool_map_digest: str,
                 pool_map: dict, file_entries: dict,
                 content_digest: str) -> dict:
    """The record object bound by ``record_digest`` (schema v2).

    ``file_entries`` maps filename to
    ``(kind, state, sha256, length, invalid_reason)``; content bytes
    and unreadable reasons are deliberately NOT bound here (they are
    bound by ``content_digest`` / the row itself). ``invalid_reason``
    IS bound: editing it via UPDATE breaks the digest. Commit and
    history verification both build the body through this one
    constructor, so recompute always agrees byte-for-byte.
    """
    files = {}
    for name in sorted(file_entries):
        kind, state, sha256, length, invalid_reason = file_entries[name]
        item: dict = {"kind": kind, "state": state}
        if sha256 is not None:
            item["sha256"] = sha256
        if length is not None:
            item["length"] = length
        if invalid_reason is not None:
            item["invalid_reason"] = invalid_reason
        files[name] = item
    return {
        "stream_id": stream_id,
        "generation_id": generation_id,
        "started_at": started_at,
        "completed_at": completed_at,
        "prev_record_digest": prev_record_digest,
        "pool_map_digest": pool_map_digest,
        "content_digest": content_digest,
        "pool_map": pool_map,
        "files": files,
    }


def record_digest_of(body_without_record: dict) -> str:
    """The hash-chain digest over the record body."""
    return hashlib.sha256(
        _canonical(body_without_record).encode("utf-8")).hexdigest()


# ── platform ─────────────────────────────────────────────────────────────

def generations_supported() -> bool:
    """Flock + dir-fsync primitives available (false on Windows).

    The sync capability check runs BEFORE any sync effect: where these
    primitives are unavailable, sync keeps LEGACY behaviour (refresh+push
    as before generations existed, no commit) and the generation view
    reports no committed generation. Monkeypatchable for the unit pin.
    """
    if os.name == "nt":
        return False
    try:
        import fcntl  # noqa: F401 - capability probe, never used here
    except ImportError:
        return False
    return hasattr(os, "O_DIRECTORY")


# ── lock ─────────────────────────────────────────────────────────────────

def _flock_exclusive(handle) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX)


def _flock_release(handle) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_UN)


class SyncLock:
    """Exclusive (blocking) flock over ``<usage_dir>/.sync.lock``.

    A small class with __enter__/__exit__ (no throw-into-generator
    semantics). OSError at open/flock/release is contained and surfaced
    as GenerationError, so command layers print a clean line (rc 1 on
    sync, read-only render on show) with no traceback — including the
    ``.sync.lock``-is-a-directory case.

    With ``collect_release_error=True``, a release/close OSError is
    RECORDED on ``release_error`` instead of raised, so a sync outcome
    computed inside the lock keeps its primary rc: the single emit
    point after the lock exits reports the recorded error as a stderr
    cleanup note only (card #2126 finding D).
    """

    def __init__(self, usage_dir, *, collect_release_error: bool = False):
        self._directory = Path(usage_dir)
        self._collect_release_error = collect_release_error
        self.release_error = None
        self._handle = None

    def __enter__(self):
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            self._handle = open(self._directory / LOCK_NAME, "a+b")
        except OSError as exc:
            self._handle = None
            raise GenerationError(
                f"cannot lock {self._directory}: {exc}") from exc
        try:
            _flock_exclusive(self._handle)
        except OSError as exc:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
            raise GenerationError(
                f"cannot lock {self._directory}: {exc}") from exc
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        handle, self._handle = self._handle, None
        if handle is None:
            return False
        error = None
        try:
            _flock_release(handle)
        except OSError as exc:
            error = exc
        try:
            handle.close()
        except OSError as exc:
            error = error or exc
        if error is not None:
            if self._collect_release_error:
                self.release_error = error
                return False
            raise GenerationError(
                f"cannot release lock {self._directory}: {error}"
            ) from error
        return False


def locked(usage_dir, *, collect_release_error: bool = False):
    """Blocking flock guard; use as ``with locked(usage_dir):``."""
    return SyncLock(usage_dir,
                    collect_release_error=collect_release_error)


# ── injectable durability primitives ─────────────────────────────────────

def _fsync_dir(directory) -> None:
    fd = os.open(str(directory),
                 os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_parent_entry(directory) -> bool:
    """fsync the parent of a newly created dir; skip where unsupported.

    Where dir fsync is unsupported (no ``O_DIRECTORY`` — the Windows
    path, where sync already keeps legacy behaviour and commit never
    runs), this documents the skip and returns False instead of raising,
    because SQLite itself still fsyncs its own files. On POSIX it MUST
    run, and a unit pin asserts the call.
    """
    if os.name == "nt" or not hasattr(os, "O_DIRECTORY"):
        return False
    _fsync_dir(Path(directory).parent)
    return True


# ── strict parsing / validation ──────────────────────────────────────────

def _dup_hook(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant {value!r}")


def _reject_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"non-finite JSON number {value!r}")
    return number


def _loads_evidence(text: str):
    """Strict evidence parse: dup keys AND NaN/Infinity rejected.

    ``parse_float`` rejects non-finite results (``1e400`` parses to
    infinity and is invalid evidence, never an ok row), while huge
    ints still parse exactly — the derivation guards the ``float()``
    overflow instead (see ``_windows_from_document``).
    """
    return json.loads(text, object_pairs_hook=_dup_hook,
                      parse_constant=_reject_constant,
                      parse_float=_reject_float)


def _check_int(value, label: str) -> int:
    if type(value) is not int:
        raise GenerationError(f"{label} must be an integer")
    return value


def _check_str(value, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise GenerationError(f"{label} must be a non-empty string")
    return value


def _check_hex(value, label: str) -> str:
    _check_str(value, label)
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise GenerationError(f"{label} is not a sha256 hex string")
    return value


def _check_exact_keys(data: dict, allowed: frozenset, label: str) -> None:
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise GenerationError(
            f"{label} has unknown fields: {', '.join(unknown)}")
    missing = sorted(set(allowed) - set(data))
    if missing:
        raise GenerationError(
            f"{label} is missing fields: {', '.join(missing)}")


def _safe_name(name: str) -> None:
    if (not name or name.startswith(".") or "/" in name or "\\" in name
            or name in (".", "..")):
        raise GenerationError(f"unsafe bundle filename {name!r}")


def validate_file_record(name: str, entry: dict) -> None:
    """One files/inputs record: present, absent, invalid, or unreadable."""
    if not isinstance(entry, dict):
        raise GenerationError(f"bundle file {name!r} is not an object")
    state = entry.get("state")
    if state == "absent":
        _check_exact_keys(entry, ALLOWED_KEYS["file_absent"],
                          f"bundle file {name!r}")
        return
    if state == "unreadable":
        _check_exact_keys(entry, ALLOWED_KEYS["file_unreadable"],
                          f"bundle file {name!r}")
        reason = entry.get("unreadable")
        if not isinstance(reason, str) or not reason:
            raise GenerationError(
                f"bundle file {name!r} unreadable reason must be a "
                "non-empty string")
        return
    if state == "present":
        _check_exact_keys(entry, ALLOWED_KEYS["file_present"],
                          f"bundle file {name!r}")
    elif state == "invalid":
        _check_exact_keys(entry, ALLOWED_KEYS["file_invalid"],
                          f"bundle file {name!r}")
        reason = entry.get("invalid")
        if not isinstance(reason, str) or not reason:
            raise GenerationError(
                f"bundle file {name!r} invalid reason must be a "
                "non-empty string")
    else:
        raise GenerationError(
            f"bundle file {name!r} has no valid state "
            "(present, absent, invalid, or unreadable)")
    _check_hex(entry["sha256"], f"bundle file {name!r} sha256")
    length = _check_int(entry["length"], f"bundle file {name!r} length")
    if length < 0:
        raise GenerationError(f"bundle file {name!r} length is not an integer")
    if not isinstance(entry["content_b64"], str):
        raise GenerationError(
            f"bundle file {name!r} content_b64 is not a string")
    try:
        raw = base64.b64decode(entry["content_b64"], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise GenerationError(
            f"bundle file {name!r} content_b64 is not base64") from exc
    if len(raw) != length:
        raise GenerationError(
            f"bundle file {name!r} length does not match content")
    if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise GenerationError(
            f"bundle file {name!r} sha256 does not match content")


# ── input staging (ONE input set, bytes in memory) ────────────────────────

def _present_record(kind: str, raw: bytes) -> dict:
    return {"kind": kind, "state": "present",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "length": len(raw),
            "content_b64": base64.b64encode(raw).decode("ascii")}


def _invalid_record(kind: str, raw: bytes, reason: str) -> dict:
    record = {"kind": kind, "state": "invalid", "invalid": reason}
    record.update({"sha256": hashlib.sha256(raw).hexdigest(),
                   "length": len(raw),
                   "content_b64": base64.b64encode(raw).decode("ascii")})
    return record


def _unreadable_record(kind: str, reason: str) -> dict:
    return {"kind": kind, "state": "unreadable", "unreadable": reason}


def _stage_evidence(kind: str, raw: "bytes | None") -> tuple:
    """(bundle file record, parsed dict or None) for staged input bytes."""
    if raw is None:
        return {"kind": kind, "state": "absent"}, None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return _invalid_record(kind, raw, f"not UTF-8: {exc}"), None
    try:
        parsed = _loads_evidence(text)
    except ValueError as exc:
        return _invalid_record(kind, raw, f"not strict JSON: {exc}"), None
    if not isinstance(parsed, dict):
        return _invalid_record(kind, raw, "not a JSON object"), None
    return _present_record(kind, raw), parsed


class StagedInputs:
    """One generation input set read ONCE under the lock (bytes in memory).

    The sync push plan and the bundle both bind to these same bytes — no
    reload of the map or pool files after the network phase. ``blobs``
    maps input filename to raw bytes (None = absent or unreadable);
    ``documents`` maps it to the strict-parsed dict (None = absent,
    strict-invalid, or unreadable, whose rows read as absent and never
    contribute values); ``file_records`` holds the ``files`` records;
    ``extra_records`` the ``inputs`` records; ``key_map_info`` is the
    ``(state, parsed)`` pair spend_windows documents
    ("absent" / "invalid" / "unreadable" / "present" — a mode-000 key
    map is unreadable, never absent); ``warnings`` holds loud
    provider-fallback read failures the sync prints to stderr.
    """

    def __init__(self, *, names, blobs, documents, file_records,
                 extra_records, key_map_info, warnings):
        self.names = names
        self.blobs = blobs
        self.documents = documents
        self.file_records = file_records
        self.extra_records = extra_records
        self.key_map_info = key_map_info
        self.warnings = warnings

    @property
    def invalid_names(self):
        """Filenames whose staged record is invalid (never contribute)."""
        return frozenset(name for name, record in self.file_records.items()
                         if record.get("state") == "invalid")

    @property
    def unreadable_names(self):
        """Filenames whose staged record is unreadable (never contribute)."""
        return frozenset(name for name, record in self.file_records.items()
                         if record.get("state") == "unreadable")


def stage_inputs(usage_dir, pool_map) -> StagedInputs:
    """Read the whole input set into memory. Raises CommitFailedError.

    The set is the map-listed files (explicit absence) UNION every
    top-level ``*.json`` file the map binds by filename OR provider
    (provider-fallback files are inputs). Dotfiles, ``grok-billing.json``
    (never a pool row), non-files, and unmapped files are not inputs.
    A provider-fallback candidate that cannot be read is surfaced, not
    skipped: state=unreadable is recorded in the bundle and a loud
    warning is returned for sync to print. Enumeration OSError on the
    usage dir itself fails the commit (rc 1).
    """
    from swarph_cli.usage import pool_for_file
    from swarph_cli.usage import xai as _xai

    directory = Path(usage_dir)
    listed = file_set(pool_map)
    warnings: list = []
    try:
        with os.scandir(directory) as entries:
            disk_files = []
            for item in entries:
                try:
                    is_file = item.is_file()
                except OSError:
                    continue
                name = item.name
                if (is_file and name.endswith(".json")
                        and not name.startswith(".")
                        and name != "grok-billing.json"):
                    disk_files.append(name)
    except FileNotFoundError:
        disk_files = []
    except OSError as exc:
        raise CommitFailedError(
            f"generation commit failed: cannot list {directory}: "
            f"{exc.strerror or exc}") from exc
    blobs: dict = {}
    unreadable_reasons: dict = {}
    for name in listed:
        try:
            blobs[name] = (directory / name).read_bytes()
        except FileNotFoundError:
            blobs[name] = None
        except OSError as exc:
            blobs[name] = None
            reason = (f"generation staging: cannot read {name}: "
                      f"{exc.strerror or exc}")
            unreadable_reasons[name] = reason
            warnings.append(reason)
    for name in sorted(disk_files):
        if name in blobs:
            continue
        try:
            raw = (directory / name).read_bytes()
        except OSError as exc:
            # Unreadable, so the provider probe is impossible: keep it
            # only when the filename alone maps to a pool. Anything else
            # is not provably an input.
            if pool_for_file(pool_map, name, None) is None:
                continue
            blobs[name] = None
            reason = (f"generation staging: cannot read {name}: "
                      f"{exc.strerror or exc}")
            unreadable_reasons[name] = reason
            warnings.append(reason)
            continue
        try:
            probe = _loads_evidence(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            probe = None
        provider = probe.get("provider") if isinstance(probe, dict) else None
        if pool_for_file(pool_map, name, provider) is None:
            continue
        blobs[name] = raw
    names = sorted(blobs)
    documents = {}
    file_records = {}
    for name in names:
        if name in unreadable_reasons:
            file_records[name] = _unreadable_record(
                "pool", unreadable_reasons[name])
            documents[name] = None
            continue
        record, parsed = _stage_evidence("pool", blobs[name])
        file_records[name] = record
        documents[name] = parsed
    # Finding A: the verdict comes from the SAME bounded private
    # reader the disk/show path uses (xai.read_key_map), with the same
    # cells show would use (the xAI pool matched by file, then by the
    # staged document's provider). Oversize and wrong-mode (0644)
    # classify exactly as show does — attribution unavailable — and
    # NEVER as absent.
    xai_document = documents.get("xai.json")
    xai_provider = (xai_document.get("provider")
                    if isinstance(xai_document, dict) else None)
    xai_pool = pool_for_file(pool_map, "xai.json", xai_provider)
    xai_cells = (xai_pool.get("cells")
                 if isinstance(xai_pool, dict) else None) or []
    key_state, key_raw, key_parsed = _xai.read_key_map(
        directory / EXTRA_INPUT_NAMES[0], xai_cells)
    if key_state == "absent":
        key_map_info = ("absent", None)
        extra_records = {EXTRA_INPUT_NAMES[0]: {"kind": "input",
                                               "state": "absent"}}
        key_raw = None
    elif key_state == "unreadable":
        # Present but unreadable (a mode-000 or 0644 key map): it stays
        # "unreadable", never absent — attribution unavailable either
        # way, but show and the view must agree on the reason.
        key_map_info = ("unreadable", None)
        reason = (f"generation staging: cannot privately read "
                  f"{EXTRA_INPUT_NAMES[0]}")
        extra_records = {EXTRA_INPUT_NAMES[0]: _unreadable_record(
            "input", reason)}
        warnings.append(reason)
        key_raw = None
    elif key_state == "invalid":
        key_map_info = ("invalid", None)
        if key_raw is not None:
            # Small-but-bad content (unparseable or shape-violating):
            # bind the bytes as invalid evidence.
            reason = (f"generation staging: {EXTRA_INPUT_NAMES[0]} "
                      f"is not a valid xAI key map")
        else:
            # Oversize: bind EMPTY content with an explicit reason
            # (binding megabytes is not evidence). The record stays
            # state invalid — never absent — so the view derives the
            # same unattributed rows show does (finding A).
            reason = (f"generation staging: {EXTRA_INPUT_NAMES[0]} "
                      f"exceeds the size bound; content not bound")
            key_raw = b""
        record = {"kind": "input", "state": "invalid",
                  "invalid": reason,
                  "sha256": hashlib.sha256(key_raw).hexdigest(),
                  "length": len(key_raw),
                  "content_b64": base64.b64encode(key_raw).decode(
                      "ascii")}
        extra_records = {EXTRA_INPUT_NAMES[0]: record}
    else:
        # Present: bind the canonical bytes of the validated mapping
        # (last-wins), so the committed record always strictly parses
        # at view time exactly as the show path classified it.
        key_raw = json.dumps(key_parsed, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
        record = {"kind": "input", "state": "present",
                  "sha256": hashlib.sha256(key_raw).hexdigest(),
                  "length": len(key_raw),
                  "content_b64": base64.b64encode(key_raw).decode("ascii")}
        key_map_info = ("present", key_parsed)
        extra_records = {EXTRA_INPUT_NAMES[0]: record}
    # The key-map bytes ride along for the commit (present/invalid bind
    # them); pool sets above (names, digests) are already fixed, so the
    # extra key cannot leak into pool membership.
    blobs[EXTRA_INPUT_NAMES[0]] = key_raw if isinstance(key_raw, bytes) else None
    return StagedInputs(names=names, blobs=blobs, documents=documents,
                        file_records=file_records,
                        extra_records=extra_records,
                        key_map_info=key_map_info, warnings=warnings)


# ── sqlite store ─────────────────────────────────────────────────────────

def _raise_if_legacy(directory: Path) -> None:
    """The retired file store is never migrated: refuse, naming the reset."""
    manifest = directory / LEGACY_MANIFEST_NAME
    generations = directory / LEGACY_DIRNAME
    if (manifest.exists() or manifest.is_symlink()
            or generations.exists() or generations.is_symlink()):
        raise CorruptStateError(
            "generation state corrupt; refusing to reset (legacy "
            "generation store present; remove it to reset the stream)")


def _connect_writer(path: Path):
    """Writer connection: WAL, FULL sync, FK, 30s busy timeout.

    The caller BEGINs IMMEDIATE *after* schema setup: ``executescript``
    implicitly commits any open transaction, so beginning first would
    silently leave the writes in autocommit.
    """
    try:
        conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    except sqlite3.Error as exc:
        raise CommitFailedError(
            f"generation commit failed: cannot open {DB_NAME}: "
            f"{exc}") from exc
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=30000;")
    except sqlite3.Error as exc:
        conn.close()
        raise CommitFailedError(
            f"generation commit failed: cannot configure {DB_NAME}: "
            f"{exc}") from exc
    return conn


def _connect_reader(path: Path):
    """Strictly read-only connection in ONE read transaction.

    Always plain ``mode=ro``: never ``immutable=1`` on this mutable
    WAL store (finding 2). ``query_only=ON`` plus the single read
    transaction gives one whole generation set even while a writer
    commits and checkpoints concurrently. ``sqlite3.DatabaseError``
    (bad header, unreadable file) is mapped to CorruptStateError here
    so every read path stays clean rc 2 with no traceback.
    """
    query = "mode=ro"
    uri = ("file:" + urllib.parse.quote(str(path), safe="/:") + "?" + query)
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30.0,
                               isolation_level=None)
    except sqlite3.Error as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"({DB_NAME} cannot be opened: {exc})") from exc
    try:
        conn.execute("PRAGMA query_only=ON;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("BEGIN;")
    except sqlite3.Error as exc:
        conn.close()
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"({DB_NAME} cannot be read: {exc})") from exc
    return conn


def _ensure_schema(conn) -> None:
    conn.executescript(_SCHEMA_DDL)


def _table_names(conn) -> set:
    """Tables present in this database (missing tables => unborn parts)."""
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    except sqlite3.DatabaseError:
        raise
    return {row[0] for row in rows}


def _read_all(conn) -> tuple:
    """(meta, generation rows, file rows, sqlite_sequence mark).

    Tolerant of a partially created (UNBORN) store: a table that does
    not exist yet reads as empty instead of raising, so the
    unborn/established decision below can tell a crashed first sync
    (recoverable) from a damaged history (refused). Raises
    ``sqlite3.DatabaseError`` on a truncated/corrupt database;
    callers map it to CorruptStateError.
    """
    tables = _table_names(conn)
    if "meta" in tables:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    else:
        meta = {}
    if "generations" in tables:
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(generations)").fetchall()}
        if "stream_id" in columns:
            gen_rows = conn.execute(
                "SELECT seq, generation_id, stream_id, started_at,"
                " completed_at, content_digest, record_digest,"
                " prev_record_digest, pool_map_digest, pool_map_json"
                " FROM generations ORDER BY seq"
            ).fetchall()
        else:
            # A pre-column backup awaiting --restore-rotate: the column
            # reads as NULL and the rotate backfills it from meta.
            gen_rows = [
                (seq, generation_id, None, started_at, completed_at,
                 content_digest, record_digest, prev_record_digest,
                 pool_map_digest, pool_map_json)
                for (seq, generation_id, started_at, completed_at,
                     content_digest, record_digest, prev_record_digest,
                     pool_map_digest, pool_map_json) in conn.execute(
                    "SELECT seq, generation_id, started_at,"
                    " completed_at, content_digest, record_digest,"
                    " prev_record_digest, pool_map_digest, pool_map_json"
                    " FROM generations ORDER BY seq").fetchall()
            ]
    else:
        gen_rows = []
    if "generation_files" in tables:
        file_rows = conn.execute(
            "SELECT seq, name, kind, state, sha256, length, content,"
            " invalid_reason FROM generation_files ORDER BY seq, kind, name"
        ).fetchall()
    else:
        file_rows = []
    if "sqlite_sequence" in tables:
        mark = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='generations'"
        ).fetchall()
    else:
        # The DDL never had AUTOINCREMENT (only constructible by hand:
        # a real crashed first sync always leaves the table): there is
        # no high-water mark to read. Callers treat None as "no mark",
        # never as a deletion.
        mark = None
    return meta, gen_rows, file_rows, mark


def _is_unborn(meta: dict, gen_rows: list, mark: list) -> bool:
    """True when the store holds NO committed history evidence at all.

    UNBORN = no meta stream row, zero generation rows, and no
    sqlite_sequence entry for generations (or a 0 entry). Partial DDL
    (some tables missing, meta with only a schema_version row) is
    UNBORN: a crashed first sync left it, and the next sync recovers
    and commits seq 1. Junk non-SQLite bytes never reach here (the
    read above raises DatabaseError first). ONE helper used by the
    sync gate and the readers.
    """
    if gen_rows:
        return False
    if isinstance(meta.get("stream_id"), str) and meta.get("stream_id"):
        return False
    if isinstance(meta.get("current_stream_id"), str) and meta.get(
            "current_stream_id"):
        return False
    for (seq,) in (mark or []):
        if isinstance(seq, int) and seq >= 1:
            return False
    return True


def _foreign_key_violations(conn) -> list:
    """Rows from ``PRAGMA foreign_key_check`` (module-level for pins)."""
    return conn.execute("PRAGMA foreign_key_check;").fetchall()


def _stored_pool_map(pool_map_json: str, seq: int) -> dict:
    """The committed pool map: duplicate-key rejection + shape.

    A duplicate pools member (or any duplicate key) in a stored map
    refuses rc 2 (finding B): exact membership is re-checked at every
    admission from the stored bytes, never trusted from the row.
    """
    try:
        pool_map = json.loads(pool_map_json,
                              object_pairs_hook=_dup_hook)
    except ValueError as exc:
        raise _refuse(f"seq {seq} pool_map is not strict JSON: "
                      f"{exc}") from exc
    if (not isinstance(pool_map, dict)
            or not isinstance(pool_map.get("pools"), list)):
        raise _refuse(f"seq {seq} pool_map has no pools list")
    seen = set()
    for entry in pool_map["pools"]:
        name = entry.get("pool") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name:
            raise _refuse(f"seq {seq} pool_map has a nameless pool")
        if name in seen:
            raise _refuse(f"seq {seq} pool_map duplicates pool {name!r}")
        seen.add(name)
    return pool_map


def _refuse(details: str) -> CorruptStateError:
    return CorruptStateError(
        "generation state corrupt; refusing to reset "
        f"({details})")


def _row_file_entries(files: list) -> dict:
    """filename -> (kind, state, sha256, length, invalid_reason)."""
    entries = {}
    for _seq, name, kind, state, sha256, length, _content, reason in files:
        entries[name] = (kind, state, sha256, length,
                         reason if state == "invalid" else None)
    return entries


def _verify_loaded(meta: dict, gen_rows: list, file_rows: list, mark: list,
                   *, moment: datetime) -> "dict | None":
    """FULL history verification; returns the stream summary or None.

    UNBORN (no history evidence at all — see ``_is_unborn``) returns
    None: the sync gate treats it as fresh and the readers report "no
    committed generation". ESTABLISHED-LOST refuses, never resets.
    Otherwise: meta sane, seqs dense ``1..max``, every row carries its
    own stream_id with ``generation_id == row_stream:seq``, row
    streams form contiguous eras by seq, the first era matches the
    store stream_id and the head era is the current stream (or, right
    after a supported rotate, the rotation source recorded in meta
    ``previous_stream_id``), stamps ordered, the chain links, every
    file row is shape-valid with matching bytes, and both digests
    recompute from the stored fields. ``sqlite_sequence`` pins the
    high-water mark so a deleted latest row refuses instead of
    silently restarting. ``moment`` backstops stamp parsing only (the
    future check is the caller's, on latest + target, with zero skew).
    """
    if not gen_rows:
        if not _is_unborn(meta, gen_rows, mark):
            raise _refuse("generation history is damaged; refusing "
                          "to reset over an established stream")
        return None
    unknown_meta = sorted(set(meta) - {"schema_version", "stream_id",
                                       "current_stream_id",
                                       "previous_stream_id"})
    if unknown_meta:
        raise _refuse(f"store meta has unknown keys: {unknown_meta}")
    if meta.get("schema_version") != str(SCHEMA_VERSION):
        raise _refuse(f"unsupported store schema_version "
                      f"{meta.get('schema_version')!r}")
    stream_id = meta.get("stream_id")
    if not isinstance(stream_id, str) or not stream_id:
        raise _refuse("store stream_id is missing")
    current_stream_id = meta.get("current_stream_id")
    if not isinstance(current_stream_id, str) or not current_stream_id:
        raise _refuse("store current_stream_id is missing")
    seqs = [row[0] for row in gen_rows]
    if seqs != list(range(1, seqs[-1] + 1)):
        raise _refuse("generation seqs are not dense 1..latest: "
                      f"{seqs}")
    if mark is None:
        # No sqlite_sequence table in this DDL (hand-built, never from
        # a real crash): density above still guards middle gaps; the
        # high-water pin cannot apply.
        pass
    elif not mark or mark[0][0] != seqs[-1]:
        raise _refuse("a committed generation was deleted; the stream "
                      "cannot restart over it")
    row_streams = [row[2] for row in gen_rows]
    if any(not isinstance(item, str) or not item for item in row_streams):
        raise _refuse("a generation row has no stream_id")
    if row_streams[0] != stream_id:
        raise _refuse("the first generation era does not match "
                      "the store stream_id")
    # Eras are contiguous runs by seq: once a stream is left it never
    # returns (a hand-built A,B,A history refuses here).
    seen_streams = {row_streams[0]}
    for earlier, later in zip(row_streams, row_streams[1:]):
        if later != earlier:
            if later in seen_streams:
                raise _refuse("generation streams do not form "
                              "contiguous eras by seq")
            seen_streams.add(earlier)
    # The head era is the current stream — except right after a
    # supported rotate, when NO row carries the fresh stream yet and
    # the restored rows must stay readable: then the head era is the
    # rotation source (meta previous_stream_id, set by the rotate in
    # the same transaction as the fresh current_stream_id).
    previous_stream_id = meta.get("previous_stream_id")
    allowed_heads = {current_stream_id}
    if isinstance(previous_stream_id, str) and previous_stream_id:
        allowed_heads.add(previous_stream_id)
    if row_streams[-1] not in allowed_heads:
        raise _refuse("the latest generation era matches neither "
                      "the store current_stream_id nor the rotation "
                      "source")
    files_by_seq: dict = {}
    for file_row in file_rows:
        files_by_seq.setdefault(file_row[0], []).append(file_row)
    # Finding 5: the exact-set check covers the files table GLOBALLY —
    # no generation_files seq may exist without its generation row (the
    # PRAGMA foreign_key_check the callers run covers it too; both are
    # asserted — a hand-inserted orphan with FK off refuses here even
    # when the pragma is unavailable).
    file_seqs = sorted({file_row[0] for file_row in file_rows})
    if any(seq not in seqs for seq in file_seqs):
        raise _refuse("generation_files holds a seq with no "
                      "generation row")
    previous_record = None
    previous_completed = None
    for row in gen_rows:
        (seq, generation_id, row_stream, started_at, completed_at,
         content_digest, record_digest, prev_record_digest,
         pool_map_digest, pool_map_json) = row
        if generation_id != f"{row_stream}:{seq}":
            raise _refuse(f"seq {seq} generation_id does not match "
                          "its row stream_id:seq")
        started = parse_time(started_at)
        completed = parse_time(completed_at)
        if started is None or completed is None:
            raise _refuse(f"seq {seq} has stamps that are not timestamps")
        if completed < started:
            raise _refuse(f"seq {seq} started_at is after completed_at")
        if previous_completed is not None and completed < previous_completed:
            raise _refuse(f"seq {seq} completed_at is before the previous "
                          "generation: clock regression")
        if prev_record_digest != previous_record:
            raise _refuse(f"seq {seq} breaks the record chain")
        pool_map = _stored_pool_map(pool_map_json, seq)
        if pool_map_digest != pool_map_digest_of(pool_map):
            raise _refuse(f"seq {seq} pool_map_digest does not match "
                          "the stored pool_map")
        files = files_by_seq.get(seq, [])
        kinds = {}
        for file_row in files:
            (_s, name, kind, state, _h, _n, _c, _r) = file_row
            kinds.setdefault(kind, []).append(name)
            _safe_name(name)
            if kind not in FILE_KINDS or state not in FILE_STATES:
                raise _refuse(f"seq {seq} file {name!r} has an "
                              "unknown kind or state")
        if sorted(kinds.get("input", [])) != sorted(EXTRA_INPUT_NAMES):
            raise _refuse(f"seq {seq} inputs do not match the known extras")
        listed = file_set(pool_map)
        pool_names = sorted(kinds.get("pool", []))
        missing = [name for name in listed if name not in pool_names]
        if missing:
            raise _refuse(f"seq {seq} is missing listed files: {missing}")
        for file_row in files:
            (_s, name, kind, state, sha256, length, content, reason) = file_row
            if state in ("present", "invalid"):
                if not isinstance(content, bytes):
                    raise _refuse(f"seq {seq} file {name!r} has no content")
                if (not isinstance(length, int) or isinstance(length, bool)
                        or length != len(content)):
                    raise _refuse(f"seq {seq} file {name!r} length does "
                                  "not match content")
                if (not isinstance(sha256, str)
                        or hashlib.sha256(content).hexdigest() != sha256):
                    raise _refuse(f"seq {seq} file {name!r} sha256 does "
                                  "not match content")
                if state == "invalid" and not reason:
                    raise _refuse(f"seq {seq} file {name!r} has no "
                                  "invalid reason")
            else:
                if content is not None or sha256 is not None or length is not None:
                    raise _refuse(f"seq {seq} file {name!r} binds bytes "
                                  "it must not bind")
                if state == "unreadable" and not reason:
                    raise _refuse(f"seq {seq} file {name!r} has no "
                                  "unreadable reason")
        blobs = {name: (content if isinstance(content, bytes) else None)
                 for (_s, name, kind, state, _h, _n, content, _r) in files
                 if kind == "pool"}
        if content_digest != compute_digest(sorted(blobs), blobs,
                                            pool_map_digest):
            raise _refuse(f"seq {seq} content_digest mismatch: content "
                          "does not match digest")
        body = _record_body(
            stream_id=row_stream, generation_id=generation_id,
            started_at=started_at, completed_at=completed_at,
            prev_record_digest=prev_record_digest,
            pool_map_digest=pool_map_digest, pool_map=pool_map,
            file_entries=_row_file_entries(files),
            content_digest=content_digest)
        if record_digest != record_digest_of(body):
            raise _refuse(f"seq {seq} record_digest mismatch: record "
                          "does not match digest")
        previous_record = record_digest
        previous_completed = completed
    return {"stream_id": stream_id,
            "current_stream_id": current_stream_id,
            "latest_seq": seqs[-1],
            "latest_record_digest": previous_record,
            "latest_completed": previous_completed}


def pool_map_digest_of(pool_map: dict) -> str:
    """Digest helper safe to call where rows shadow ``pool_map_digest``.

    The verifier unpacks each row's ``pool_map_digest`` column into a
    local, so the bare module name is shadowed there — this alias keeps
    the recompute readable.
    """
    return pool_map_digest(pool_map)


def _raise_if_restore_pending(directory: Path) -> None:
    """The supported-restore gate: a present marker refuses everything.

    While ``generations.restore-pending`` exists, sync, view and list
    all refuse rc 2 "restore pending" (sync prints its single null
    outcome per §D): the operator is mid-restore and the installed DB
    is not yet admitted. The marker itself is never state to verify —
    only its presence matters.
    """
    marker = Path(directory) / RESTORE_MARKER
    try:
        present = marker.exists() or marker.is_symlink()
    except OSError:
        present = False
    if present:
        raise CorruptStateError(
            "generation state restore pending "
            f"(resolve it with --restore-rotate)")


def _load_and_verify(conn, *, moment: datetime) -> tuple:
    """_read_all + foreign_key_check + _verify_loaded (ONE admission).

    Every admit (sync gate, view, list, commit, rotate) runs the full
    history verification AND ``PRAGMA foreign_key_check`` (finding 5:
    any violation refuses rc 2). Returns ``(summary, loaded)`` where
    summary is None for UNBORN and loaded is the raw read tuple.
    """
    try:
        meta, gen_rows, file_rows, mark = _read_all(conn)
    except sqlite3.DatabaseError as exc:
        raise _refuse(f"{DB_NAME} is not a readable store: "
                      f"{exc}") from exc
    try:
        violations = _foreign_key_violations(conn)
    except sqlite3.DatabaseError as exc:
        raise _refuse(f"{DB_NAME} is not a readable store: "
                      f"{exc}") from exc
    if violations:
        raise _refuse("foreign_key_check found "
                      f"{len(violations)} violation(s): a file row "
                      "references no generation")
    summary = _verify_loaded(meta, gen_rows, file_rows, mark,
                             moment=moment)
    return summary, (meta, gen_rows, file_rows, mark)


def _check_not_future(label: str, completed: datetime, moment: datetime,
                      generation_id: str) -> None:
    """Zero-skew future-evidence check: the reader clock is authority."""
    if (completed - moment).total_seconds() > 0:
        raise _refuse(f"generation {generation_id} {label} completed_at "
                      "is in the future: future evidence is never "
                      "admitted")


# ── seq allocation / commit ──────────────────────────────────────────────

def _insert_generation_row(conn, *, seq: int, generation_id: str,
                           stream_id: str, started_at: str,
                           completed_at: str, content_digest: str,
                           record_digest: str, prev_record_digest,
                           pool_map_digest: str,
                           pool_map_json: str) -> None:
    """Module-level insert so fault-injection tests can patch it."""
    conn.execute(
        "INSERT INTO generations(seq, generation_id, stream_id,"
        " started_at, completed_at, content_digest, record_digest,"
        " prev_record_digest, pool_map_digest, pool_map_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (seq, generation_id, stream_id, started_at, completed_at,
         content_digest, record_digest, prev_record_digest,
         pool_map_digest, pool_map_json))


def _insert_file_rows(conn, seq: int, file_params: list) -> None:
    """Module-level insert so fault-injection tests can patch it."""
    conn.executemany(
        "INSERT INTO generation_files(seq, name, kind, state, sha256,"
        " length, content, invalid_reason)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [(seq,) + tuple(params) for params in file_params])


def _close_quietly(conn) -> None:
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _warn_after_commit(generation_id: str, what: str, exc: BaseException,
                       ) -> None:
    """Post-commit failures are stderr warnings, never outcome changes."""
    print(f"generation store: warning: post-commit {what} failed: "
          f"{exc} (generation {generation_id} is committed)",
          file=sys.stderr)


def _checkpoint_wal(conn) -> None:
    """Best-effort ``wal_checkpoint(TRUNCATE)`` (module-level for pins)."""
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")


def _strict_pool_map(pool_map: dict) -> tuple:
    """Reject non-finite pool-map numbers; return (digest, canonical JSON).

    The pool map is operator config, not evidence, but a NaN/Infinity
    inside it would poison every derived row — sync refuses (rc 1)
    instead of committing an unusable generation.
    """
    try:
        canonical = json.dumps(pool_map, sort_keys=True,
                               separators=(",", ":"),
                               allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise CommitFailedError(
            "generation commit failed: pool map is not strict JSON: "
            f"{exc}") from exc
    return pool_map_digest(pool_map), canonical


def check_syncable(usage_dir) -> "dict | None":
    """Fail-fast gate for sync: legacy/corrupt/restore state refuses.

    Opens the store strictly read-only and runs FULL history
    verification (dense seqs, chain, digest recomputes, FK check); the
    latest generation completed in the reader's future refuses with
    zero skew. Returns None when fresh (no DB yet) or UNBORN (a
    crashed first sync left no history evidence: the commit recovers),
    else the stream summary. Raises CorruptStateError (caller: rc 2,
    no refresh, no push, no commit).
    """
    directory = Path(usage_dir)
    _raise_if_legacy(directory)
    _raise_if_restore_pending(directory)
    db = directory / DB_NAME
    if not db.exists():
        return None
    conn = _connect_reader(db)
    try:
        summary, _loaded = _load_and_verify(conn, moment=now())
        if summary is not None:
            _check_not_future("latest", summary["latest_completed"],
                              now(),
                              f"{summary['stream_id']}"
                              f":{summary['latest_seq']}")
        # UNBORN (summary None): sync proceeds and recovers; readers
        # report "no committed generation" for the same state.
        conn.execute("COMMIT;")
    except GenerationError:
        _close_quietly(conn)
        raise
    except sqlite3.DatabaseError as exc:
        _close_quietly(conn)
        raise _refuse(f"{DB_NAME} is not a readable store: "
                      f"{exc}") from exc
    _close_quietly(conn)
    return summary


def commit(usage_dir, pool_map: dict, started_at: datetime,
           staged: StagedInputs, *, usage_dir_created=None,
           state_root_created=None) -> dict:
    """Commit one generation from staged inputs; returns the entry dict.

    Caller holds ``locked(usage_dir)`` and staged the inputs BEFORE the
    roster push (the push plan and this commit bind the same bytes).
    ``completed_at`` is sampled AFTER the inputs were staged, just before
    the write. ``usage_dir_created``/``state_root_created`` are the
    pre-lock existence observations from the CLI path (finding 4):
    None means "decide from current state" (direct callers).

    Ordering (finding 4): after dir creation, BEFORE the generation
    transaction, fsync ``state_root.parent`` when the state root was
    created this run and ``usage_dir.parent`` when the usage dir was —
    EIO on either is rc 1 with no generation. When the DB file is new,
    the schema DDL commits in its own connection first (still UNBORN),
    then ``_fsync_dir(usage_dir)`` covers the db/-wal/-shm entries —
    EIO is rc 1 with no generation (retry recovers). One generation
    transaction then mints the stream (first time) + the generation
    row + file rows; COMMIT; then a best-effort
    ``wal_checkpoint(TRUNCATE)``. Post-commit failures (checkpoint,
    usage-dir fsync) are stderr warnings only. Raises
    CorruptStateError / ClockRegressionError (rc 2) or
    CommitFailedError (rc 1).
    """
    directory = Path(usage_dir)
    state_root = directory.parent
    if usage_dir_created is None:
        usage_dir_created = not directory.is_dir()
    if state_root_created is None:
        state_root_created = not state_root.is_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CommitFailedError(
            f"generation commit failed: cannot create {directory}: "
            f"{exc.strerror or exc}") from exc
    if state_root_created:
        try:
            _fsync_parent_entry(state_root)
        except OSError as exc:
            raise CommitFailedError(
                f"generation commit failed: cannot fsync the parent of "
                f"{state_root}: {exc.strerror or exc}") from exc
    if usage_dir_created:
        try:
            _fsync_parent_entry(directory)
        except OSError as exc:
            raise CommitFailedError(
                f"generation commit failed: cannot fsync the parent of "
                f"{directory}: {exc.strerror or exc}") from exc
    _raise_if_legacy(directory)
    _raise_if_restore_pending(directory)
    map_digest, map_json = _strict_pool_map(pool_map)
    db = directory / DB_NAME
    db_missing = not db.exists()
    moment = now()
    if db_missing:
        # Schema-only commit first (still UNBORN: no generation rows,
        # no stream): a crash here recovers on retry. Then fsync the
        # usage dir for the db/-wal/-shm entries BEFORE any
        # generation row exists.
        schema_conn = _connect_writer(db)
        try:
            _ensure_schema(schema_conn)
        except (sqlite3.Error, OSError) as exc:
            _close_quietly(schema_conn)
            raise CommitFailedError(
                f"generation commit failed: cannot create the schema "
                f"on {DB_NAME}: {exc}") from exc
        _close_quietly(schema_conn)
        try:
            _fsync_dir(directory)
        except OSError as exc:
            raise CommitFailedError(
                f"generation commit failed: cannot fsync {directory}: "
                f"{exc.strerror or exc}") from exc
    conn = _connect_writer(db)
    minted = False
    try:
        _ensure_schema(conn)
        try:
            conn.execute("BEGIN IMMEDIATE;")
        except sqlite3.Error as exc:
            raise CommitFailedError(
                f"generation commit failed: cannot begin on {DB_NAME}: "
                f"{exc}") from exc
        summary, _loaded = _load_and_verify(conn, moment=moment)
        if summary is None:
            # UNBORN recovery: a crashed first sync may have left a
            # schema_version row (or partial DDL), so the mint is
            # INSERT OR REPLACE, never a bare INSERT.
            stream_id = uuid.uuid4().hex
            conn.execute("INSERT OR REPLACE INTO meta(key, value)"
                         " VALUES (?,?)",
                         ("schema_version", str(SCHEMA_VERSION)))
            conn.execute("INSERT OR REPLACE INTO meta(key, value)"
                         " VALUES (?,?)",
                         ("stream_id", stream_id))
            conn.execute("INSERT OR REPLACE INTO meta(key, value)"
                         " VALUES (?,?)",
                         ("current_stream_id", stream_id))
            conn.execute("INSERT OR REPLACE INTO meta(key, value)"
                         " VALUES (?,?)",
                         ("previous_stream_id", stream_id))
            minted = True
            row_stream = stream_id
            previous_record = None
            previous_completed = None
            seq = 1
        else:
            stream_id = summary["stream_id"]
            row_stream = summary["current_stream_id"]
            previous_record = summary["latest_record_digest"]
            previous_completed = summary["latest_completed"]
            seq = summary["latest_seq"] + 1

        completed = now()
        if completed < started_at:
            raise ClockRegressionError(
                "generation state corrupt; refusing to reset "
                "(completed_at is before started_at: clock regression)")
        if (previous_completed is not None
                and completed < previous_completed):
            raise ClockRegressionError(
                "generation state corrupt; refusing to reset "
                "(completed_at is before the previous generation: "
                "clock regression)")

        generation_id = f"{row_stream}:{seq}"
        started_stamp = iso_us(started_at)
        completed_stamp = iso_us(completed)
        file_entries = {}
        file_params = []
        pool_names = []
        for name in staged.names:
            record = staged.file_records[name]
            kind = record["kind"]
            state = record["state"]
            validate_file_record(name, record)
            if state in ("present", "invalid"):
                raw = staged.blobs[name]
                if not isinstance(raw, bytes):
                    raise CommitFailedError(
                        "generation commit failed: staged bytes missing "
                        f"for {name!r}")
                sha256 = record["sha256"]
                length = record["length"]
                content = raw
                reason = (record.get("invalid")
                          if state == "invalid" else None)
            else:
                sha256 = None
                length = None
                content = None
                reason = record.get("unreadable")
            file_entries[name] = (kind, state, sha256, length, reason
                                  if state == "invalid" else None)
            file_params.append((name, kind, state, sha256, length,
                                content, reason))
            if kind == "pool":
                pool_names.append(name)
        extra_names = sorted(staged.extra_records)
        if extra_names != sorted(EXTRA_INPUT_NAMES):
            raise CommitFailedError(
                "generation commit failed: staged inputs do not match "
                "the known extras")
        for name in extra_names:
            record = staged.extra_records[name]
            kind = record["kind"]
            state = record["state"]
            validate_file_record(f"inputs/{name}", record)
            if state in ("present", "invalid"):
                key_bytes = staged.blobs.get(name)
                if not isinstance(key_bytes, bytes):
                    raise CommitFailedError(
                        "generation commit failed: staged bytes missing "
                        f"for inputs/{name}")
                sha256 = record["sha256"]
                length = record["length"]
                content_bytes = key_bytes
                reason = (record.get("invalid")
                          if state == "invalid" else None)
            else:
                sha256 = None
                length = None
                content_bytes = None
                reason = (record.get("unreadable")
                          if state == "unreadable" else None)
            file_entries[name] = (kind, state, sha256, length, reason
                                  if state == "invalid" else None)
            file_params.append((name, kind, state, sha256, length,
                                content_bytes, reason))
        blobs = {name: staged.blobs[name]
                 for name in pool_names}
        content_digest = compute_digest(sorted(pool_names), blobs,
                                        map_digest)
        body = _record_body(
            stream_id=row_stream, generation_id=generation_id,
            started_at=started_stamp, completed_at=completed_stamp,
            prev_record_digest=previous_record,
            pool_map_digest=map_digest, pool_map=pool_map,
            file_entries=file_entries, content_digest=content_digest)
        record_digest = record_digest_of(body)
        _insert_generation_row(
            conn, seq=seq, generation_id=generation_id,
            stream_id=row_stream,
            started_at=started_stamp, completed_at=completed_stamp,
            content_digest=content_digest, record_digest=record_digest,
            prev_record_digest=previous_record,
            pool_map_digest=map_digest, pool_map_json=map_json)
        _insert_file_rows(conn, seq, file_params)
        try:
            conn.execute("COMMIT;")
        except sqlite3.Error as exc:
            raise CommitFailedError(
                f"generation commit failed: {exc}") from exc
    except GenerationError:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        _close_quietly(conn)
        raise
    except (sqlite3.Error, OSError) as exc:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        _close_quietly(conn)
        raise CommitFailedError(
            f"generation commit failed: {exc}") from exc
    try:
        _checkpoint_wal(conn)
    except sqlite3.Error as exc:
        _warn_after_commit(generation_id, "wal checkpoint", exc)
    _close_quietly(conn)
    if db_missing or minted:
        # The DB file (and -wal/-shm entries) are new directory
        # entries: fsync the usage dir so the commit survives a
        # crash. Best effort — the COMMIT above is already durable.
        try:
            _fsync_dir(directory)
        except OSError as exc:
            _warn_after_commit(generation_id, "usage-dir fsync", exc)
    return {"seq": seq, "generation_id": generation_id,
            "stream_id": stream_id,
            "started_at": started_stamp, "completed_at": completed_stamp,
            "content_digest": content_digest,
            "record_digest": record_digest}


# ── read view ────────────────────────────────────────────────────────────

def _assemble_bundle(stream_id: str, row: tuple, files: list) -> tuple:
    """(entry, bundle) for one verified generation row + its file rows."""
    (seq, generation_id, row_stream, started_at, completed_at,
     content_digest, record_digest, prev_record_digest, _map_digest,
     pool_map_json) = row
    pool_map = json.loads(pool_map_json)
    file_records: dict = {}
    input_records: dict = {}
    for (_s, name, kind, state, sha256, length, content, reason) in files:
        if state in ("present", "invalid"):
            record = {"kind": kind, "state": state,
                      "sha256": sha256, "length": length,
                      "content_b64": base64.b64encode(content).decode(
                          "ascii")}
            if state == "invalid":
                record["invalid"] = reason
        elif state == "unreadable":
            record = {"kind": kind, "state": state,
                      "unreadable": reason}
        else:
            record = {"kind": kind, "state": state}
        validate_file_record(name, record)
        if kind == "pool":
            file_records[name] = record
        else:
            input_records[name] = record
    entry = {"seq": seq, "generation_id": generation_id,
             "stream_id": stream_id,
             "started_at": started_at, "completed_at": completed_at,
             "content_digest": content_digest,
             "record_digest": record_digest}
    bundle = {"schema_version": SCHEMA_VERSION, "stream_id": stream_id,
              "seq": seq, "generation_id": generation_id,
              "started_at": started_at, "completed_at": completed_at,
              "prev_record_digest": prev_record_digest,
              "pool_map_digest": _map_digest, "pool_map": pool_map,
              "files": file_records, "inputs": input_records,
              "content_digest": content_digest,
              "record_digest": record_digest}
    return entry, bundle


def _select_target(gen_rows: list, files_by_seq: dict, *,
                   seq=None, generation_id=None) -> tuple:
    """The requested verified row + its file rows (orphans impossible).

    Density + chain verification already ran: every listed seq exists,
    so a missing --seq/--id is "no committed generation", never a gap.
    """
    if seq is not None:
        if type(seq) is not int or seq < 1:
            raise GenerationError(f"no committed generation with seq {seq!r}")
        matches = [row for row in gen_rows if row[0] == seq]
        if not matches:
            raise GenerationError(f"no committed generation with seq {seq}")
        wanted = matches[0]
    elif generation_id is not None:
        if not isinstance(generation_id, str) or not generation_id:
            raise GenerationError("no committed generation with that id")
        matches = [row for row in gen_rows if row[1] == generation_id]
        if not matches:
            raise GenerationError(
                f"no committed generation {generation_id!r}")
        wanted = matches[0]
    else:
        wanted = gen_rows[-1]
    return wanted, files_by_seq.get(wanted[0], [])


def load_committed(usage_dir, *, seq=None, generation_id=None):
    """(entry, bundle) for the read view; raises GenerationError.

    Default: the latest generation. ``seq``/``generation_id`` select
    one verified row. Opens plain ``mode=ro`` (never ``immutable=1``)
    with ``query_only=ON`` in ONE read transaction: full history
    verification plus row/file selection is snapshot-consistent under
    concurrent writers. The latest (and any --seq target) with
    ``completed_at`` past the reader clock refuses with zero skew.
    """
    if seq is not None and generation_id is not None:
        raise GenerationError("--seq and --id are mutually exclusive")
    directory = Path(usage_dir)
    _raise_if_legacy(directory)
    _raise_if_restore_pending(directory)
    db = directory / DB_NAME
    if not db.exists():
        raise GenerationError("no committed generation")
    conn = _connect_reader(db)
    try:
        summary, (_meta, gen_rows, file_rows, _mark) = _load_and_verify(
            conn, moment=now())
        if summary is None:
            raise GenerationError("no committed generation")
        moment = now()
        _check_not_future("latest", summary["latest_completed"], moment,
                          f"{summary['stream_id']}"
                          f":{summary['latest_seq']}")
        files_by_seq: dict = {}
        for file_row in file_rows:
            files_by_seq.setdefault(file_row[0], []).append(file_row)
        wanted, wanted_files = _select_target(
            gen_rows, files_by_seq, seq=seq, generation_id=generation_id)
        _check_not_future(f"seq {wanted[0]}",
                          parse_time(wanted[4]), moment, wanted[1])
        entry, bundle = _assemble_bundle(wanted[2], wanted,
                                         wanted_files)
        conn.execute("COMMIT;")
    except GenerationError:
        _close_quietly(conn)
        raise
    except sqlite3.DatabaseError as exc:
        _close_quietly(conn)
        raise _refuse(f"{DB_NAME} is not a readable store: "
                      f"{exc}") from exc
    _close_quietly(conn)
    return entry, bundle


def derive_rows(bundle: dict) -> list:
    """Rows as a PURE FUNCTION OF THE BUNDLE (never touches live state).

    Fully in memory: the bundle file BLOBs become ``documents`` for
    ``collect_rows(..., documents=...)``, which performs ZERO filesystem
    reads in that mode (no TemporaryDirectory anywhere in the view), and
    the source read_at/resets_at strings ride through verbatim
    (microseconds preserved). Reads nothing outside the bundle; writes
    nowhere. A present file whose bytes fail strict parse is corrupt
    state (committed data always parses — only an external edit faking
    the digests could produce this).
    """
    from swarph_cli.usage import collect_rows

    completed_at = parse_time(bundle["completed_at"])
    documents = {}
    for name, record in bundle["files"].items():
        if record.get("state") != "present":
            documents[name] = None
            continue
        raw = base64.b64decode(record["content_b64"])
        try:
            documents[name] = _loads_evidence(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CorruptStateError(
                "generation state corrupt; refusing to reset "
                f"(generation file {name!r} does not parse: "
                f"{exc})") from exc
    extra = bundle.get("inputs", {}).get(EXTRA_INPUT_NAMES[0],
                                         {"state": "absent"})
    state = extra.get("state", "absent")
    if state == "absent":
        key_map_info: tuple = ("absent", None)
    elif state == "invalid":
        key_map_info = ("invalid", None)
    elif state == "unreadable":
        key_map_info = ("unreadable", None)
    else:
        raw = base64.b64decode(extra["content_b64"])
        try:
            key_map_info = ("present", _loads_evidence(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CorruptStateError(
                "generation state corrupt; refusing to reset "
                f"(generation input {EXTRA_INPUT_NAMES[0]!r} does not "
                f"parse: {exc})") from exc
    return collect_rows(usage_dir=None, pool_map=bundle["pool_map"],
                        now=completed_at, snapshot=None,
                        documents=documents,
                        xai_key_map_info=key_map_info)


def file_facts(bundle: dict) -> dict:
    """Per-pool-file validity facts for the view JSON (no code reading)."""
    facts = {}
    for name in sorted(bundle["files"]):
        record = bundle["files"][name]
        state = record.get("state", "absent")
        facts[name] = {
            "state": state,
            "sha256": record.get("sha256"),
            "invalid_reason": (record.get("invalid")
                               or record.get("unreadable")),
        }
    for name in sorted(bundle.get("inputs", {})):
        record = bundle["inputs"][name]
        facts[f"inputs/{name}"] = {
            "state": record.get("state", "absent"),
            "sha256": record.get("sha256"),
            "invalid_reason": (record.get("invalid")
                               or record.get("unreadable")),
        }
    return facts


def list_generations(usage_dir) -> dict:
    """The committed history, whole-read: verified or refused.

    Returns ``{stream_id, generations:[{seq, generation_id,
    completed_at, content_digest, record_digest}], gaps:[]}``. Gaps are
    impossible now (a deleted row breaks density and refuses), so
    ``gaps`` is always empty — the old orphans wart is gone with the
    file store. ANY invalidity raises (whole-read rc 2, no partial
    admit); zero generations raises "no committed generation".
    """
    directory = Path(usage_dir)
    _raise_if_legacy(directory)
    _raise_if_restore_pending(directory)
    db = directory / DB_NAME
    if not db.exists():
        raise GenerationError("no committed generation")
    conn = _connect_reader(db)
    try:
        summary, (_meta, gen_rows, _file_rows, _mark) = _load_and_verify(
            conn, moment=now())
        if summary is None:
            raise GenerationError("no committed generation")
        _check_not_future("latest", summary["latest_completed"], now(),
                          f"{summary['stream_id']}"
                          f":{summary['latest_seq']}")
        payload = {
            "stream_id": summary["stream_id"],
            "generations": [
                {"seq": row[0], "generation_id": row[1],
                 "completed_at": row[4], "content_digest": row[5],
                 "record_digest": row[6]}
                for row in gen_rows
            ],
            "gaps": [],
        }
        conn.execute("COMMIT;")
    except GenerationError:
        _close_quietly(conn)
        raise
    except sqlite3.DatabaseError as exc:
        _close_quietly(conn)
        raise _refuse(f"{DB_NAME} is not a readable store: "
                      f"{exc}") from exc
    _close_quietly(conn)
    return payload


# ── supported restore ────────────────────────────────────────────────────

def mark_restore_pending(usage_dir) -> Path:
    """Create the restore marker (caller holds the sync flock).

    While the marker exists, sync/view/list all refuse rc 2 "restore
    pending". The operator then stops everything and installs a
    consistent backup generations.db out of band, then runs
    ``--restore-rotate``. A second mark while one is pending refuses
    rc 2 (no double-mark). The marker file itself is fsynced, then the
    usage dir, so the pending state survives a crash.
    """
    directory = Path(usage_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CommitFailedError(
            f"generation restore mark failed: cannot create "
            f"{directory}: {exc.strerror or exc}") from exc
    marker = directory / RESTORE_MARKER
    try:
        if marker.exists() or marker.is_symlink():
            raise GenerationError(
                "generation restore already pending "
                f"({RESTORE_MARKER} exists: resolve it with "
                "--restore-rotate)")
    except OSError as exc:
        raise CommitFailedError(
            f"generation restore mark failed: cannot stat "
            f"{marker}: {exc.strerror or exc}") from exc
    stamp = iso_us(now())
    try:
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write(f"restore pending since {stamp}\n")
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(directory)
    except OSError as exc:
        raise CommitFailedError(
            f"generation restore mark failed: cannot write "
            f"{marker}: {exc.strerror or exc}") from exc
    return marker


def rotate_restored(usage_dir) -> dict:
    """Admit the installed backup under a FRESH stream (holds flock).

    Requires the marker (else rc 2). Fully verifies the installed DB
    with the existing history verification — corrupt refuses rc 2 and
    the marker STAYS. Pre-column backups gain the stream_id column
    (backfilled from meta) before verification; a missing
    ``current_stream_id`` is backfilled from ``stream_id`` (there is
    no deployed v1, so this only ever fires in constructed states).
    Rotation then sets meta ``current_stream_id`` to a fresh uuid
    (recording the old one as ``previous_stream_id``) in ONE
    transaction. Restored rows keep their ORIGINAL generation_ids
    (old stream) and stay readable — the head era may be the rotation
    source until the next sync; the next sync commits max+1 under the
    new stream, so stream:seq is never reused. The usage dir is
    fsynced, the marker unlinked, and the usage dir fsynced again.
    """
    directory = Path(usage_dir)
    marker = directory / RESTORE_MARKER
    try:
        pending = marker.exists() or marker.is_symlink()
    except OSError as exc:
        raise CommitFailedError(
            f"generation restore rotate failed: cannot stat "
            f"{marker}: {exc.strerror or exc}") from exc
    if not pending:
        raise GenerationError(
            "no generation restore is pending "
            f"(mark one first with --restore-mark)")
    db = directory / DB_NAME
    if not db.exists():
        raise GenerationError(
            "generation restore rotate refused: no installed "
            f"{DB_NAME} to admit (marker stays)")
    try:
        conn = _connect_writer(db)
    except CommitFailedError as exc:
        # A truncated/junk installed backup fails the writer setup
        # (even the header magic can survive a 64-byte truncation, so
        # no header probe can distinguish this): opening the install
        # for verification is itself verification — failure refuses
        # rc 2 with the marker staying.
        raise _refuse(f"{DB_NAME} is not a readable store: "
                      f"{exc}") from exc
    try:
        try:
            _ensure_schema(conn)
        except sqlite3.Error as exc:
            _close_quietly(conn)
            raise _refuse(f"{DB_NAME} is not a readable store: "
                          f"{exc}") from exc
        try:
            conn.execute("BEGIN IMMEDIATE;")
        except sqlite3.Error as exc:
            raise CommitFailedError(
                f"generation restore rotate failed: cannot begin on "
                f"{DB_NAME}: {exc}") from exc
        try:
            columns = {row[1] for row in conn.execute(
                "PRAGMA table_info(generations)").fetchall()}
            if "stream_id" not in columns:
                conn.execute(
                    "ALTER TABLE generations ADD COLUMN stream_id TEXT")
            meta_rows = dict(conn.execute(
                "SELECT key, value FROM meta").fetchall())
            old_stream = meta_rows.get("stream_id")
            if not isinstance(old_stream, str) or not old_stream:
                raise _refuse("installed backup has no stream_id")
            conn.execute(
                "UPDATE generations SET stream_id=? "
                "WHERE stream_id IS NULL", (old_stream,))
            if not isinstance(meta_rows.get("current_stream_id"), str) or \
                    not meta_rows.get("current_stream_id"):
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                    ("current_stream_id", old_stream))
            summary, _loaded = _load_and_verify(conn, moment=now())
            if summary is None:
                raise _refuse("installed backup holds no committed "
                              "generation")
            fresh = uuid.uuid4().hex
            if fresh == summary["current_stream_id"]:
                fresh = uuid.uuid4().hex
            conn.execute(
                "UPDATE meta SET value=? WHERE key='current_stream_id'",
                (fresh,))
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                ("previous_stream_id", summary["current_stream_id"]))
            conn.execute("COMMIT;")
        except GenerationError:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise _refuse(f"{DB_NAME} is not a readable store: "
                          f"{exc}") from exc
    finally:
        _close_quietly(conn)
    try:
        _fsync_dir(directory)
        os.unlink(marker)
        _fsync_dir(directory)
    except OSError as exc:
        raise CommitFailedError(
            f"generation restore rotate failed: cannot clear "
            f"{marker}: {exc.strerror or exc}") from exc
    return {"stream_id": summary["stream_id"],
            "current_stream_id": fresh,
            "latest_seq": summary["latest_seq"]}
