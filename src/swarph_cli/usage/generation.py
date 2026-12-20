"""Card #2126 — ``swarph usage sync`` commits an atomic generation record.

State under the usage dir (``<state-root>/usage``):

- ``generations/gen-<seq:020d>.json``: IMMUTABLE bundle files, never
  modified after rename. A bundle file listed in NO manifest entry is an
  orphan: never served (``--seq``/``--id``/``--list``/view only admit
  manifest entries), and its seq is never reused — seq allocation counts
  orphan filenames. Orphans are harmless crash residue; an explicit
  stream reset = delete the manifest, ``generations/``, and the log
  together (documented; no code path does it implicitly).
- ``generation.json``: the HISTORY MANIFEST (schema_version 2):
  ``{schema_version, stream_id, entries: [{seq, generation_id,
  started_at, completed_at, content_digest, record_digest, bundle}]}``.
  ONLY listed entries are committed.
- ``generations/committed.log``: append-only, one canonical-JSON line
  per commit ``{seq, generation_id, record_digest}``, appended +
  file-fsynced BEFORE the manifest swap. Validation cross-checks manifest
  entries == log lines (seq set plus record digests); a manifest
  rollback/truncation mismatches and refuses rc 2 everywhere
  (view/list/sync). A torn trailing log line (crash between append and
  fsync) likewise refuses until an operator removes it; if the manifest
  swap itself fails after the log append, the next sync refuses
  (log-ahead-of-manifest) until the operator drops the trailing log line
  or resets the stream.
- ``.sync.lock``: flock serializing ALL sync paths per usage dir.

BUNDLE (schema_version 2): ``{schema_version, stream_id, seq,
generation_id, started_at, completed_at, prev_record_digest,
pool_map_digest, pool_map, files, inputs, content_digest,
record_digest}``. ``stream_id`` is a uuid4 hex minted at the first commit
and persisted by being inside every bundle and the manifest.
``generation_id`` is ``"<stream_id>:<seq>"``. ``started_at`` is sampled
INSIDE the flock at sync start, ``completed_at`` is sampled AFTER the
pool inputs are collected (bytes staged in memory) just before the
bundle write; both are UTC ISO with MICROSECONDS and a ``Z`` suffix.
``files`` maps every filename in the commit's input set to ``{"sha256",
"length", "content_b64"}``, ``{"absent": true}``, or ``{"invalid":
"<reason>", "sha256", "length", "content_b64"}`` (bytes still bound; an
invalid file never contributes values — its rows read as absent). The
input set is the sorted union of every filename in every pool's
``"files"`` list in the pool map at commit time (a listed file missing
on disk is ``{"absent": true}``; a listed file present but unreadable
fails the commit) UNION every top-level ``*.json`` file the pool map
maps by filename OR provider (provider-fallback files like ``alt.json``
are inputs with explicit membership). ``inputs`` carries the same
treatment for extra view inputs beyond pool files (currently
``xai-key-map.json``, the xAI attribution map). ``prev_record_digest``
is the previous committed entry's ``record_digest`` (null for seq 1) —
a hash chain.

DIGESTS: ``content_digest`` keeps the v1 semantics exactly (pool
bytes+map only; identical inputs => identical content_digest): sha256
over, per filename in sorted order, ``name + sha256hex(raw) or ABSENT +
length``, plus ``"pool_map\\n" + map_digest + "\\n"``, where
``map_digest`` is the sha256 hex of the canonical JSON of the pool map.
``record_digest`` = sha256 of the canonical JSON
(``json.dumps(sort_keys=True, separators=(",", ":"))``, UTF-8) of the
bundle object WITHOUT its ``record_digest`` field (metadata bound:
times, stream, seq, map, files, inputs all covered).

COMMIT (called under the ``.sync.lock`` flock with staged inputs):
allocation reads the manifest, the log, and ``generations/`` for the max
seq; next is max+1. A corrupt manifest/log, or bundles existing with no
manifest, REFUSES (never silently resets). Clock regression
(``completed_at`` before ``started_at`` or before the previous entry's)
refuses. Durability order: mkdir ``generations/`` => fsync usage dir;
bundle temp write => file fsync => rename => fsync generations dir;
``committed.log`` append => file fsync => fsync generations dir (the
log entry is a new directory entry whenever the log file itself is new);
manifest temp => file fsync => rename => fsync the usage dir. A failure
before the manifest rename leaves the prior generation fully readable.
If the usage-dir fsync AFTER the rename fails, readers can no longer
trust durability: ``INDETERMINATE`` is reported and no success is
announced. All bundles are kept (catch-up, no cleanup).

READ VIEW: the generation view/list, before admitting, fsyncs the usage
dir and ``generations/`` (the reader barrier: a previous writer's
renames are durable-or-absent after the barrier; best-effort, an OSError
is rc 2, and the barrier changes no bytes so the read-only-state-bytes
contract holds). It then opens the manifest entry (or the requested one)
and derives rows as a PURE FUNCTION OF THE BUNDLE, fully in memory:
``collect_rows(..., documents={...}, ...)`` performs ZERO filesystem
reads in that mode (no TemporaryDirectory anywhere in the view), and the
source's own read_at/resets_at strings ride through verbatim
(microseconds preserved). The view NEVER writes: no refresh, no snapshot
save, no lock acquisition that creates state. Remote PUTs are never
rolled back: if the roster push succeeded but a later local step fails,
the rc reflects the local failure and no generation commits.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from swarph_cli.usage import parse_time, pool_for_file

SCHEMA_VERSION = 2
MANIFEST_NAME = "generation.json"
POINTER_NAME = MANIFEST_NAME  # historic name; the pointer is now a manifest
GENERATIONS_DIRNAME = "generations"
LOCK_NAME = ".sync.lock"
LOG_NAME = "committed.log"
NOW_ENV_VAR = "SWARPH_USAGE_NOW"
#: Reader skew allowance: a bundle completed more than this far in the
#: reader's future is future evidence and never admitted.
FUTURE_SKEW_SECONDS = 300
#: Extra view inputs beyond pool files, bundled under "inputs".
EXTRA_INPUT_NAMES = ("xai-key-map.json",)

#: Exact shapes (F4): validators reject unknown AND missing fields at
#: every level. Pool-map internals keep their own validator.
ALLOWED_KEYS = {
    "manifest": frozenset({"schema_version", "stream_id", "entries"}),
    "entry": frozenset({"seq", "generation_id", "started_at",
                        "completed_at", "content_digest", "record_digest",
                        "bundle"}),
    "bundle": frozenset({"schema_version", "stream_id", "seq",
                         "generation_id", "started_at", "completed_at",
                         "prev_record_digest", "pool_map_digest", "pool_map",
                         "files", "inputs", "content_digest",
                         "record_digest"}),
    "file_present": frozenset({"sha256", "length", "content_b64"}),
    "file_invalid": frozenset({"invalid", "sha256", "length",
                               "content_b64"}),
    "file_absent": frozenset({"absent"}),
    "log": frozenset({"seq", "generation_id", "record_digest"}),
}


def bundle_name(seq: int) -> str:
    """``generations/gen-<seq:020d>.json`` relative bundle path."""
    return f"{GENERATIONS_DIRNAME}/gen-{seq:020d}.json"


class GenerationError(Exception):
    """Any generation failure; the command layer maps it to rc 2."""


class CorruptStateError(GenerationError):
    """Manifest/log/bundles refuse a reset: caller returns rc 2, writes nothing."""


class ClockRegressionError(CorruptStateError):
    """The clock moved backwards: caller returns rc 2, writes nothing."""


class CommitFailedError(GenerationError):
    """Staging or commit I/O failed: caller returns rc 1, writes nothing."""


class IndeterminateError(GenerationError):
    """Usage-dir fsync failed AFTER the manifest rename: rc 3, INDETERMINATE."""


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
    """UTC ISO with MICROSECONDS and a Z suffix (bundle/manifest stamps)."""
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
    ``blobs`` maps filename to raw bytes (None = absent); invalid files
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
    """Canonical JSON: sorted keys, compact separators (log + digests)."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def record_digest_of(bundle_without_record: dict) -> str:
    """The hash-chain digest over the whole bundle minus record_digest."""
    return hashlib.sha256(
        _canonical(bundle_without_record).encode("utf-8")).hexdigest()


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
    """

    def __init__(self, usage_dir):
        self._directory = Path(usage_dir)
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
            raise GenerationError(
                f"cannot release lock {self._directory}: {error}"
            ) from error
        return False


def locked(usage_dir):
    """Blocking flock guard; use as ``with locked(usage_dir):``."""
    return SyncLock(usage_dir)


# ── injectable durability primitives ─────────────────────────────────────

def _fsync_dir(directory) -> None:
    fd = os.open(str(directory),
                 os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_file(fileno) -> None:
    os.fsync(fileno)


def _os_replace(src, dst) -> None:
    os.replace(src, dst)


def _mkdir_all(path) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)


def _write_atomic(directory, target_name: str, payload: bytes) -> None:
    """Temp file + flush + file fsync + rename into place.

    The caller fsyncs the directory. Raises OSError (the commit maps it
    to CommitFailedError, or to IndeterminateError after the manifest).
    """
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            _fsync_file(handle.fileno())
        _os_replace(tmp_name, str(Path(directory) / target_name))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_log(path, record: dict) -> None:
    """Append one canonical-JSON line + file fsync. Raises OSError."""
    line = (_canonical(record) + "\n").encode("utf-8")
    with open(path, "ab") as handle:
        handle.write(line)
        handle.flush()
        _fsync_file(handle.fileno())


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


def _loads_strict(text: str):
    """Duplicate-key-rejecting JSON (manifest/log/bundle envelopes)."""
    return json.loads(text, object_pairs_hook=_dup_hook)


def _loads_evidence(text: str):
    """Strict evidence parse: dup keys AND NaN/Infinity rejected."""
    return json.loads(text, object_pairs_hook=_dup_hook,
                      parse_constant=_reject_constant)


def _read_json_strict(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise GenerationError(
            f"cannot decode {path.name}: not UTF-8 ({exc})") from exc
    except OSError as exc:
        raise GenerationError(
            f"cannot read {path.name}: {exc.strerror or exc}") from exc
    try:
        data = _loads_strict(text)
    except ValueError as exc:
        raise GenerationError(f"cannot parse {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise GenerationError(f"{path.name} is not a JSON object")
    return data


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
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise GenerationError(
            f"{label} has unknown fields: {', '.join(unknown)}")
    missing = sorted(allowed - set(data))
    if missing:
        raise GenerationError(
            f"{label} is missing fields: {', '.join(missing)}")


def _safe_name(name: str) -> None:
    if (not name or name.startswith(".") or "/" in name or "\\" in name
            or name in (".", "..")):
        raise GenerationError(f"unsafe bundle filename {name!r}")


def validate_file_record(name: str, entry: dict) -> None:
    """One files/inputs record: absent, present, or invalid (never mixed)."""
    if not isinstance(entry, dict):
        raise GenerationError(f"bundle file {name!r} is not an object")
    if "absent" in entry or "invalid" in entry:
        if entry.get("absent") is True:
            _check_exact_keys(entry, ALLOWED_KEYS["file_absent"],
                              f"bundle file {name!r}")
            return
        if isinstance(entry.get("invalid"), str) and entry["invalid"]:
            _check_exact_keys(entry, ALLOWED_KEYS["file_invalid"],
                              f"bundle file {name!r}")
        else:
            raise GenerationError(
                f"bundle file {name!r} mixes absent with content")
    else:
        _check_exact_keys(entry, ALLOWED_KEYS["file_present"],
                          f"bundle file {name!r}")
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


def validate_bundle(data: dict) -> dict:
    """Bundle shape + digest + file-set proof; raises GenerationError."""
    if not isinstance(data, dict):
        raise GenerationError("bundle is not a JSON object")
    _check_exact_keys(data, ALLOWED_KEYS["bundle"], "bundle")
    if data["schema_version"] != SCHEMA_VERSION:
        raise GenerationError(
            f"unsupported bundle schema_version {data['schema_version']!r}")
    stream_id = _check_str(data["stream_id"], "bundle stream_id")
    seq = _check_int(data["seq"], "bundle seq")
    if seq < 1:
        raise GenerationError("bundle seq must be >= 1")
    generation_id = _check_str(data["generation_id"], "bundle generation_id")
    if generation_id != f"{stream_id}:{seq}":
        raise GenerationError(
            "bundle generation_id does not match stream_id:seq")
    for label in ("started_at", "completed_at"):
        stamp = _check_str(data[label], f"bundle {label}")
        if parse_time(stamp) is None:
            raise GenerationError(f"bundle {label} is not a timestamp")
    prev = data["prev_record_digest"]
    if seq == 1:
        if prev is not None:
            raise GenerationError(
                "bundle prev_record_digest must be null for seq 1")
    else:
        _check_hex(prev, "bundle prev_record_digest")
    pool_map = data["pool_map"]
    if not isinstance(pool_map, dict) or not isinstance(pool_map.get("pools"), list):
        raise GenerationError("bundle pool_map has no pools list")
    map_digest = _check_hex(data["pool_map_digest"], "bundle pool_map_digest")
    if map_digest != pool_map_digest(pool_map):
        raise GenerationError(
            "bundle pool_map_digest does not match embedded pool_map")
    files = data["files"]
    if not isinstance(files, dict):
        raise GenerationError("bundle files is not an object")
    listed = file_set(pool_map)
    missing = [name for name in listed if name not in files]
    if missing:
        raise GenerationError(
            f"bundle is missing listed files: {missing}")
    inputs = data["inputs"]
    if not isinstance(inputs, dict):
        raise GenerationError("bundle inputs is not an object")
    if sorted(inputs) != sorted(EXTRA_INPUT_NAMES):
        raise GenerationError("bundle inputs do not match the known extras")
    blobs: dict = {}
    for name in sorted(files):
        _safe_name(name)
        entry = files[name]
        validate_file_record(name, entry)
        if entry.get("absent") is True:
            if name not in listed:
                raise GenerationError(
                    f"bundle file {name!r} is absent but not listed")
            blobs[name] = None
            continue
        raw = base64.b64decode(entry["content_b64"])
        blobs[name] = raw
        if name in listed:
            continue
        # A non-listed file must justify itself from its own content:
        # it was committed only because its (filename, provider) mapped
        # to a pool. (Unparseable non-listed files are never committed,
        # so an invalid record here is unjustifiable.)
        if "invalid" in entry:
            raise GenerationError(
                f"bundle file {name!r} is not a generation input")
        try:
            parsed = _loads_evidence(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed = None
        provider = parsed.get("provider") if isinstance(parsed, dict) else None
        if pool_for_file(pool_map, name, provider) is None:
            raise GenerationError(
                f"bundle file {name!r} is not a generation input")
    for name in sorted(inputs):
        _safe_name(name)
        validate_file_record(f"inputs/{name}", inputs[name])
    _check_hex(data["content_digest"], "bundle content_digest")
    if data["content_digest"] != compute_digest(sorted(files), blobs,
                                                map_digest):
        raise GenerationError(
            "bundle content_digest mismatch: content does not match digest")
    _check_hex(data["record_digest"], "bundle record_digest")
    rest = {k: v for k, v in data.items() if k != "record_digest"}
    if data["record_digest"] != record_digest_of(rest):
        raise GenerationError(
            "bundle record_digest mismatch: bundle does not match digest")
    return data


def validate_entry(stream_id: str, entry: dict) -> dict:
    """One manifest entry: shape + stream agreement; raises GenerationError."""
    if not isinstance(entry, dict):
        raise GenerationError("manifest entry is not a JSON object")
    _check_exact_keys(entry, ALLOWED_KEYS["entry"], "manifest entry")
    seq = _check_int(entry["seq"], "manifest entry seq")
    if seq < 1:
        raise GenerationError("manifest entry seq must be >= 1")
    generation_id = _check_str(entry["generation_id"],
                               "manifest entry generation_id")
    if generation_id != f"{stream_id}:{seq}":
        raise GenerationError(
            "manifest entry generation_id does not match stream_id:seq")
    for label in ("started_at", "completed_at"):
        stamp = _check_str(entry[label], f"manifest entry {label}")
        if parse_time(stamp) is None:
            raise GenerationError(
                f"manifest entry {label} is not a timestamp")
    _check_hex(entry["content_digest"], "manifest entry content_digest")
    _check_hex(entry["record_digest"], "manifest entry record_digest")
    bundle = _check_str(entry["bundle"], "manifest entry bundle")
    if bundle != bundle_name(seq):
        raise GenerationError("manifest entry bundle does not match seq")
    return entry


def validate_manifest(data: dict) -> dict:
    """History-manifest shape; raises GenerationError."""
    if not isinstance(data, dict):
        raise GenerationError("manifest is not a JSON object")
    _check_exact_keys(data, ALLOWED_KEYS["manifest"], "manifest")
    if data["schema_version"] != SCHEMA_VERSION:
        raise GenerationError(
            f"unsupported manifest schema_version {data['schema_version']!r}")
    stream_id = _check_str(data["stream_id"], "manifest stream_id")
    entries = data["entries"]
    if not isinstance(entries, list):
        raise GenerationError("manifest entries is not a list")
    seen = set()
    previous = 0
    for item in entries:
        entry = validate_entry(stream_id, item)
        if entry["seq"] in seen:
            raise GenerationError(
                f"manifest lists seq {entry['seq']} twice")
        seen.add(entry["seq"])
        if entry["seq"] <= previous:
            raise GenerationError("manifest entries are not in seq order")
        previous = entry["seq"]
    return data


def validate_log_record(record: dict) -> dict:
    """One committed.log line; raises GenerationError."""
    if not isinstance(record, dict):
        raise GenerationError("log line is not a JSON object")
    _check_exact_keys(record, ALLOWED_KEYS["log"], "log line")
    seq = _check_int(record["seq"], "log line seq")
    if seq < 1:
        raise GenerationError("log line seq must be >= 1")
    _check_str(record["generation_id"], "log line generation_id")
    _check_hex(record["record_digest"], "log line record_digest")
    return record


# ── input staging (ONE input set, bytes in memory) ────────────────────────

def _present_record(raw: bytes) -> dict:
    return {"sha256": hashlib.sha256(raw).hexdigest(),
            "length": len(raw),
            "content_b64": base64.b64encode(raw).decode("ascii")}


def _invalid_record(raw: bytes, reason: str) -> dict:
    record = {"invalid": reason}
    record.update(_present_record(raw))
    return record


def _stage_evidence(raw: "bytes | None") -> tuple:
    """(bundle file record, parsed dict or None) for staged input bytes."""
    if raw is None:
        return {"absent": True}, None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return _invalid_record(raw, f"not UTF-8: {exc}"), None
    try:
        parsed = _loads_evidence(text)
    except ValueError as exc:
        return _invalid_record(raw, f"not strict JSON: {exc}"), None
    if not isinstance(parsed, dict):
        return _invalid_record(raw, "not a JSON object"), None
    return _present_record(raw), parsed


class StagedInputs:
    """One generation input set read ONCE under the lock (bytes in memory).

    The sync push plan and the bundle both bind to these same bytes — no
    reload of the map or pool files after the network phase. ``blobs``
    maps input filename to raw bytes (None = absent); ``documents`` maps
    it to the strict-parsed dict (None = absent or strict-invalid, whose
    rows read as absent and never contribute values); ``file_records``
    holds the bundle ``files`` records; ``extra_records`` the bundle
    ``inputs`` records; ``key_map_info`` is the ``(state, parsed)`` pair
    spend_windows documents ("absent" / "invalid" / "present").
    """

    def __init__(self, *, names, blobs, documents, file_records,
                 extra_records, key_map_info):
        self.names = names
        self.blobs = blobs
        self.documents = documents
        self.file_records = file_records
        self.extra_records = extra_records
        self.key_map_info = key_map_info

    @property
    def invalid_names(self):
        """Filenames whose staged record is invalid (never contribute)."""
        return frozenset(name for name, record in self.file_records.items()
                         if "invalid" in record)


def stage_inputs(usage_dir, pool_map) -> StagedInputs:
    """Read the whole input set into memory. Raises CommitFailedError.

    The set is the map-listed files (explicit absence) UNION every
    top-level ``*.json`` file the map binds by filename OR provider
    (provider-fallback files are inputs). Dotfiles, ``grok-billing.json``
    (never a pool row), non-files, and unmapped files are not inputs.
    """
    from swarph_cli.usage import pool_for_file
    from swarph_cli.usage import xai as _xai

    directory = Path(usage_dir)
    listed = file_set(pool_map)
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
    for name in listed:
        try:
            blobs[name] = (directory / name).read_bytes()
        except FileNotFoundError:
            blobs[name] = None
        except OSError as exc:
            raise CommitFailedError(
                f"generation commit failed: cannot read {name}: "
                f"{exc.strerror or exc}") from exc
    for name in sorted(disk_files):
        if name in blobs:
            continue
        try:
            raw = (directory / name).read_bytes()
        except OSError:
            continue  # parity with read_document tolerance for extras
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
        record, parsed = _stage_evidence(blobs[name])
        file_records[name] = record
        documents[name] = parsed
    try:
        key_raw = (directory / EXTRA_INPUT_NAMES[0]).read_bytes()
    except FileNotFoundError:
        key_raw = None
    except OSError:
        # Present but unreadable: unavailable, like the disk reader's
        # None. The record shape cannot bind bytes it cannot read, so the
        # record says absent while the state stays invalid (unattributed).
        key_raw = b""
        key_unreadable = True
    else:
        key_unreadable = False
    if key_raw is None:
        key_map_info: tuple = ("absent", None)
        extra_records = {EXTRA_INPUT_NAMES[0]: {"absent": True}}
    elif key_unreadable or len(key_raw) > _xai._MAX_BODY:
        key_map_info = ("invalid", None)
        extra_records = {EXTRA_INPUT_NAMES[0]: {"absent": True}}
    else:
        record, parsed = _stage_evidence(key_raw)
        if "invalid" in record:
            key_map_info = ("invalid", None)
        else:
            key_map_info = ("present", parsed)
        extra_records = {EXTRA_INPUT_NAMES[0]: record}
    return StagedInputs(names=names, blobs=blobs, documents=documents,
                        file_records=file_records,
                        extra_records=extra_records,
                        key_map_info=key_map_info)


# ── committed state: manifest + log + bundles ────────────────────────────

def _bundle_seq_from_name(path: Path) -> "int | None":
    name = path.name
    if not (name.startswith("gen-") and name.endswith(".json")):
        return None
    digits = name[len("gen-"):-len(".json")]
    if not digits.isdigit():
        return None
    try:
        seq = int(digits)
    except ValueError:
        return None
    return seq if seq >= 1 else None


def _scan_bundle_seqs(usage_dir) -> list:
    """Seq numbers of ``generations/gen-*.json`` files present on disk.

    A missing generations dir means no bundles. Any other enumeration
    OSError refuses (never a silent empty list).
    """
    generations = Path(usage_dir) / GENERATIONS_DIRNAME
    try:
        entries = list(generations.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(cannot list {GENERATIONS_DIRNAME}: "
            f"{exc.strerror or exc})") from exc
    seqs = []
    for path in entries:
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        seq = _bundle_seq_from_name(path)
        if seq is not None:
            seqs.append(seq)
    return sorted(seqs)


def read_manifest(usage_dir) -> "dict | None":
    """Validated history manifest, or None when no manifest file exists."""
    path = Path(usage_dir) / MANIFEST_NAME
    if not path.is_symlink() and not path.exists():
        return None
    if not path.is_file():
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"({MANIFEST_NAME} is not a file)")
    try:
        data = _read_json_strict(path)
    except GenerationError as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"({MANIFEST_NAME} {exc})") from exc
    try:
        return validate_manifest(data)
    except GenerationError as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"({MANIFEST_NAME} {exc})") from exc


def _read_log(usage_dir) -> list:
    """Validated committed.log records ([] when the log is absent)."""
    path = Path(usage_dir) / GENERATIONS_DIRNAME / LOG_NAME
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(cannot read {LOG_NAME}: {exc.strerror or exc})") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"({LOG_NAME} is not UTF-8: {exc})") from exc
    records = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line:
            continue
        try:
            record = _loads_strict(line)
        except ValueError as exc:
            raise CorruptStateError(
                "generation state corrupt; refusing to reset "
                f"({LOG_NAME} line {lineno}: {exc})") from exc
        try:
            records.append(validate_log_record(record))
        except GenerationError as exc:
            raise CorruptStateError(
                "generation state corrupt; refusing to reset "
                f"({LOG_NAME} line {lineno}: {exc})") from exc
    seen = set()
    for record in records:
        if record["seq"] in seen:
            raise CorruptStateError(
                "generation state corrupt; refusing to reset "
                f"({LOG_NAME} lists seq {record['seq']} twice)")
        seen.add(record["seq"])
    return records


def _manifest_log_mismatch(manifest, log_records) -> "str | None":
    """None when manifest entries == log lines, else a diff description."""
    manifest_map = {}
    if manifest is not None:
        for entry in manifest["entries"]:
            manifest_map[entry["seq"]] = (entry["generation_id"],
                                          entry["record_digest"])
    log_map = {r["seq"]: (r["generation_id"], r["record_digest"])
               for r in log_records}
    if manifest_map == log_map:
        return None
    only_manifest = sorted(set(manifest_map) - set(log_map))
    only_log = sorted(set(log_map) - set(manifest_map))
    differing = sorted(seq for seq in set(manifest_map) & set(log_map)
                       if manifest_map[seq] != log_map[seq])
    parts = []
    if only_manifest:
        parts.append(f"manifest-only seqs {only_manifest}")
    if only_log:
        parts.append(f"log-only seqs {only_log}")
    if differing:
        parts.append(f"divergent seqs {differing}")
    return "; ".join(parts) or "empty state mismatch"


def _check_bundle_times(bundle: dict, now: datetime) -> None:
    started = parse_time(bundle["started_at"])
    completed = parse_time(bundle["completed_at"])
    if completed < started:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundle {bundle['generation_id']} started_at is after "
            "completed_at)")
    skew = (completed - now).total_seconds()
    if skew > FUTURE_SKEW_SECONDS:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundle {bundle['generation_id']} completed_at is in the "
            "future: future evidence is never admitted)")


def _load_and_validate_bundle(directory: Path, stream_id: str,
                               entry: dict, prev_record, *,
                               now: datetime) -> dict:
    """The manifest entry's bundle, fully validated (chain + times)."""
    try:
        data = _read_json_strict(directory / entry["bundle"])
    except GenerationError as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundle {entry['bundle']} {exc})") from exc
    try:
        bundle = validate_bundle(data)
    except GenerationError as exc:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundle {entry['bundle']} {exc})") from exc
    if bundle["stream_id"] != stream_id:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundle {entry['bundle']} stream_id does not match "
            "the manifest stream)")
    for key in ("seq", "generation_id", "content_digest",
                "record_digest"):
        if bundle.get(key) != entry.get(key):
            raise CorruptStateError(
                "generation state corrupt; refusing to reset "
                f"(bundle {entry['bundle']} {key} does not match "
                "the manifest entry)")
    if bundle["prev_record_digest"] != prev_record:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundle {entry['bundle']} breaks the record chain)")
    _check_bundle_times(bundle, now)
    return bundle


def _load_validated_state(usage_dir, *, now: datetime) -> tuple:
    """(manifest|None, log_records, bundle_seqs) after full validation.

    Raises CorruptStateError (rc 2): corrupt manifest/log, manifest/log
    mismatch, orphan bundles with no manifest, or ANY listed bundle
    failing exists/shape/seq/stream/digest/chain/times validation.
    """
    directory = Path(usage_dir)
    manifest = read_manifest(directory)
    log_records = _read_log(directory)
    mismatch = _manifest_log_mismatch(manifest, log_records)
    if mismatch is not None:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(manifest/log mismatch: {mismatch})")
    seqs = _scan_bundle_seqs(directory)
    if manifest is None and seqs:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundles exist but {MANIFEST_NAME} is missing)")
    entries = manifest["entries"] if manifest is not None else []
    # The chain links each bundle to the previous LISTED entry's record
    # (a jumped orphan seq leaves a numeric hole with an intact chain).
    prev_record = None
    for entry in entries:
        _load_and_validate_bundle(directory, manifest["stream_id"], entry,
                                  prev_record, now=now)
        prev_record = entry["record_digest"]
    return manifest, log_records, seqs


def check_syncable(usage_dir) -> "dict | None":
    """Fail-fast gate for sync: corrupt state refuses before any effect.

    Validates the manifest (strict parse: duplicate keys rejected, UTF-8
    errors clean), the log cross-check, and EVERY listed bundle (exists,
    strict shape, filename seq == bundle seq == entry seq,
    generation_id/stream match, record_digest recompute, chain prev
    links, started<=completed, completed not > now+5min). Returns the
    validated manifest (or None when fresh). Raises CorruptStateError
    (caller: rc 2, no refresh, no push, no commit).
    """
    manifest, _log_records, _seqs = _load_validated_state(
        usage_dir, now=now())
    return manifest


# ── seq allocation / commit ──────────────────────────────────────────────

def commit(usage_dir, pool_map: dict, started_at: datetime,
           staged: StagedInputs) -> dict:
    """Commit one generation from staged inputs; returns the manifest entry.

    Caller holds ``locked(usage_dir)`` and staged the inputs BEFORE the
    roster push (the push plan and this bundle bind the same bytes).
    ``completed_at`` is sampled AFTER the inputs were staged, just before
    the bundle write. Raises CorruptStateError / ClockRegressionError
    (rc 2), CommitFailedError (rc 1), IndeterminateError (rc 3,
    INDETERMINATE after the manifest rename).
    """
    directory = Path(usage_dir)
    manifest, log_records, bundle_seqs = _load_validated_state(
        directory, now=now())
    entries = manifest["entries"] if manifest is not None else []
    manifest_seqs = [entry["seq"] for entry in entries]
    log_seqs = [record["seq"] for record in log_records]
    previous_seq = max(manifest_seqs) if manifest_seqs else 0
    previous_record = entries[-1]["record_digest"] if entries else None
    previous_completed = (parse_time(entries[-1]["completed_at"])
                          if entries else None)
    stream_id = manifest["stream_id"] if manifest is not None else uuid.uuid4().hex
    seq = max([previous_seq] + log_seqs + bundle_seqs + [0]) + 1

    completed = now()
    if completed < started_at:
        raise ClockRegressionError(
            "generation state corrupt; refusing to reset "
            "(completed_at is before started_at: clock regression)")
    if previous_completed is not None and completed < previous_completed:
        raise ClockRegressionError(
            "generation state corrupt; refusing to reset "
            "(completed_at is before the previous generation: "
            "clock regression)")

    names = staged.names
    map_digest = pool_map_digest(pool_map)
    content = compute_digest(names, staged.blobs, map_digest)
    bundle = {
        "schema_version": SCHEMA_VERSION,
        "stream_id": stream_id,
        "seq": seq,
        "generation_id": f"{stream_id}:{seq}",
        "started_at": iso_us(started_at),
        "completed_at": iso_us(completed),
        "prev_record_digest": previous_record,
        "pool_map_digest": map_digest,
        "pool_map": pool_map,
        "files": staged.file_records,
        "inputs": staged.extra_records,
        "content_digest": content,
    }
    bundle["record_digest"] = record_digest_of(bundle)
    entry = {
        "seq": seq,
        "generation_id": bundle["generation_id"],
        "started_at": bundle["started_at"],
        "completed_at": bundle["completed_at"],
        "content_digest": content,
        "record_digest": bundle["record_digest"],
        "bundle": bundle_name(seq),
    }

    generations = directory / GENERATIONS_DIRNAME
    try:
        _mkdir_all(generations)
        _fsync_dir(directory)
        _write_atomic(generations, f"gen-{seq:020d}.json",
                      (json.dumps(bundle, indent=2) + "\n").encode("utf-8"))
        _fsync_dir(generations)
        _append_log(generations / LOG_NAME,
                    {"seq": seq, "generation_id": bundle["generation_id"],
                     "record_digest": bundle["record_digest"]})
        _fsync_dir(generations)
        previous_entries = [dict(item) for item in entries]
        manifest_doc = {"schema_version": SCHEMA_VERSION,
                        "stream_id": stream_id,
                        "entries": previous_entries + [entry]}
        _write_atomic(directory, MANIFEST_NAME,
                      (json.dumps(manifest_doc, indent=2) + "\n"
                       ).encode("utf-8"))
    except OSError as exc:
        raise CommitFailedError(
            f"generation commit failed: {exc.strerror or exc}") from exc
    try:
        _fsync_dir(directory)
    except OSError as exc:
        raise IndeterminateError(
            f"INDETERMINATE: generation {bundle['generation_id']} "
            f"renamed but the usage dir fsync failed: {exc}") from exc
    return entry


# ── read view ────────────────────────────────────────────────────────────

def _reader_barrier(usage_dir) -> None:
    """fsync usage_dir + generations/ before admitting (metadata-only).

    A previous writer's renames are durable-or-absent after the barrier.
    Best-effort: OSError is rc 2. Changes no bytes, so the
    read-only-state-bytes contract holds. Caller checked the dir exists.
    """
    directory = Path(usage_dir)
    try:
        _fsync_dir(directory)
    except OSError as exc:
        raise GenerationError(
            f"cannot admit generation state: {exc}") from exc
    generations = directory / GENERATIONS_DIRNAME
    if generations.is_dir():
        try:
            _fsync_dir(generations)
        except OSError as exc:
            raise GenerationError(
                f"cannot admit generation state: {exc}") from exc


def load_committed(usage_dir, *, seq=None, generation_id=None):
    """(manifest-entry|None, bundle) for the read view; raises GenerationError.

    Default: the latest manifest entry. ``seq``/``generation_id`` admit
    that manifest entry only — unlisted bundle files (orphans) are NEVER
    served, even straight after a successful sync. The requested bundle
    is fully validated (shape, digests, entry agreement, chain prev link
    against the manifest, started<=completed, completed not in the
    reader's future); older listed bundles are not re-read.
    """
    directory = Path(usage_dir)
    if seq is not None and generation_id is not None:
        raise GenerationError("--seq and --id are mutually exclusive")
    if not directory.is_dir():
        raise GenerationError("no committed generation")
    _reader_barrier(directory)
    manifest = read_manifest(directory)
    if manifest is None:
        raise GenerationError("no committed generation")
    log_records = _read_log(directory)
    mismatch = _manifest_log_mismatch(manifest, log_records)
    if mismatch is not None:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(manifest/log mismatch: {mismatch})")
    entries = manifest["entries"]
    if not entries:
        raise GenerationError("no committed generation")
    if seq is not None:
        if type(seq) is not int or seq < 1:
            raise GenerationError(f"no committed generation with seq {seq!r}")
        matches = [item for item in entries if item["seq"] == seq]
        if not matches:
            raise GenerationError(f"no committed generation with seq {seq}")
        wanted = matches[0]
    elif generation_id is not None:
        if not isinstance(generation_id, str) or not generation_id:
            raise GenerationError("no committed generation with that id")
        matches = [item for item in entries
                   if item["generation_id"] == generation_id]
        if not matches:
            raise GenerationError(
                f"no committed generation {generation_id!r}")
        wanted = matches[0]
    else:
        wanted = entries[-1]
    below = [item for item in entries if item["seq"] < wanted["seq"]]
    prev_record = max(below, key=lambda item: item["seq"])[
        "record_digest"] if below else None
    bundle = _load_and_validate_bundle(directory, manifest["stream_id"],
                                       wanted, prev_record, now=now())
    return wanted, bundle


def derive_rows(bundle: dict) -> list:
    """Rows as a PURE FUNCTION OF THE BUNDLE (never touches live state).

    Fully in memory: the bundle files become ``documents`` for
    ``collect_rows(..., documents=...)``, which performs ZERO filesystem
    reads in that mode (no TemporaryDirectory anywhere in the view), and
    the source read_at/resets_at strings ride through verbatim. Reads
    nothing outside the bundle; writes nowhere.
    """
    from swarph_cli.usage import collect_rows

    completed_at = parse_time(bundle["completed_at"])
    documents = {}
    for name, record in bundle["files"].items():
        if record.get("absent") is True or "invalid" in record:
            documents[name] = None
            continue
        raw = base64.b64decode(record["content_b64"])
        documents[name] = json.loads(raw.decode("utf-8"))
    extra = bundle.get("inputs", {}).get(EXTRA_INPUT_NAMES[0],
                                         {"absent": True})
    if extra.get("absent") is True:
        key_map_info: tuple = ("absent", None)
    elif "invalid" in extra:
        key_map_info = ("invalid", None)
    else:
        raw = base64.b64decode(extra["content_b64"])
        key_map_info = ("present", json.loads(raw.decode("utf-8")))
    return collect_rows(usage_dir=None, pool_map=bundle["pool_map"],
                        now=completed_at, snapshot=None,
                        documents=documents,
                        xai_key_map_info=key_map_info)


def _entry_summary(entry: dict) -> dict:
    return {"seq": entry["seq"],
            "generation_id": entry["generation_id"],
            "started_at": entry["started_at"],
            "completed_at": entry["completed_at"],
            "content_digest": entry["content_digest"],
            "record_digest": entry["record_digest"],
            "bundle": entry["bundle"]}


def list_generations(usage_dir) -> tuple:
    """(payload, has_invalid): the committed history, never orphans.

    ``generations`` holds one summary per VALID manifest entry only.
    A listed bundle that is missing or fails validation is reported in
    ``invalid`` (a deleted bundle is invalid, never silently dropped).
    ``gaps`` holds committed seqs in ``1..latest`` with no manifest entry
    (log vs manifest). ``uncommitted_bundles`` counts bundle files no
    manifest entry lists (orphans: crash residue or hand-seeded, never
    served). has_invalid is true on ANY invalidity — malformed manifest,
    manifest/log mismatch, invalid listed bundle, or gaps — and the
    caller returns rc 2.
    """
    directory = Path(usage_dir)
    if not directory.is_dir():
        return ({"stream_id": None, "generations": [], "gaps": [],
                 "invalid": [], "uncommitted_bundles": 0}, False)
    _reader_barrier(directory)
    invalid = []
    manifest = None
    try:
        manifest = read_manifest(directory)
    except GenerationError as exc:
        invalid.append({"seq": None, "path": MANIFEST_NAME,
                        "error": str(exc)})
    log_records: list = []
    log_error: "str | None" = None
    try:
        log_records = _read_log(directory)
    except GenerationError as exc:
        log_error = str(exc)
        invalid.append({"seq": None,
                        "path": f"{GENERATIONS_DIRNAME}/{LOG_NAME}",
                        "error": str(exc)})
    mismatch = None
    if manifest is not None and log_error is None:
        mismatch = _manifest_log_mismatch(manifest, log_records)
        if mismatch is not None:
            invalid.append({"seq": None,
                            "path": f"{GENERATIONS_DIRNAME}/{LOG_NAME}",
                            "error": "manifest/log mismatch: "
                                     f"{mismatch}"})
    entries = (manifest["entries"] if manifest is not None
               and mismatch is None else [])
    now_moment = now()
    valid = []
    for entry in entries:
        below = [item for item in entries if item["seq"] < entry["seq"]]
        prev_record = (max(below, key=lambda item: item["seq"])[
            "record_digest"] if below else None)
        try:
            _load_and_validate_bundle(directory, manifest["stream_id"],
                                      entry, prev_record,
                                      now=now_moment)
        except GenerationError as exc:
            invalid.append({"seq": entry["seq"], "path": entry["bundle"],
                            "error": str(exc)})
            continue
        valid.append(_entry_summary(entry))
    committed = {entry["seq"] for entry in entries} | {
        record["seq"] for record in log_records}
    latest = max(committed) if committed else 0
    manifest_seqs = {entry["seq"] for entry in entries}
    gaps = [n for n in range(1, latest + 1) if n not in manifest_seqs]
    try:
        bundle_seqs = set(_scan_bundle_seqs(directory))
    except GenerationError as exc:
        invalid.append({"seq": None, "path": GENERATIONS_DIRNAME,
                        "error": str(exc)})
        bundle_seqs = set()
    uncommitted = sorted(seq for seq in bundle_seqs if seq not in manifest_seqs)
    stream_id = manifest["stream_id"] if manifest is not None else None
    if stream_id is None and valid:
        stream_id = valid[0]["generation_id"].partition(":")[0]
    payload = {"stream_id": stream_id, "generations": valid, "gaps": gaps,
               "invalid": invalid,
               "uncommitted_bundles": len(uncommitted)}
    return payload, bool(invalid or gaps)
