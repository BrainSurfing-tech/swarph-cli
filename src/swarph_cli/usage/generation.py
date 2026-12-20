"""Card #2126 — ``swarph usage sync`` commits an atomic generation record.

State under the usage dir (``<state-root>/usage``):

- ``generations/gen-<seq:020d>.json``: IMMUTABLE bundle files, never
  modified after rename.
- ``generation.json``: the single atomic POINTER (latest committed).
- ``.sync.lock``: flock serializing ALL sync paths per usage dir.

BUNDLE (schema_version 1): ``{schema_version, stream_id, seq,
generation_id, started_at, completed_at, pool_map_digest, pool_map,
files, digest}``. ``stream_id`` is a uuid4 hex minted at the first
commit and persisted by being inside every bundle+pointer.
``generation_id`` is ``"<stream_id>:<seq>"``. ``started_at`` is taken
at sync start, ``completed_at`` just before pointer publish; both are
UTC ISO with MICROSECONDS and a ``Z`` suffix. ``files`` maps every
filename in the file set to ``{"sha256", "length", "content_b64"}``
or ``{"absent": true}``. The file set is the sorted union of every
filename in every pool's ``"files"`` list in the pool map AT COMMIT
TIME. A listed file missing on disk is recorded ``{"absent": true}``
(explicit absence, never invented); a listed file present but
unreadable (OSError) fails the commit.

DIGEST (exact byte definition): let ``map_digest`` be the sha256 hex
of the canonical JSON of the loaded pool map (``json.dumps`` with
``sort_keys=True``, ``separators=(",", ":")``, UTF-8 encoded). Then::

    digest = sha256(concat.encode("utf-8")).hexdigest()

where ``concat`` is, for each filename in sorted order, the string

    filename + "\\n" + (sha256hex(raw_bytes) if present else "ABSENT")
        + "\\n" + str(length or 0) + "\\n"

and finally the string ``"pool_map\\n" + map_digest + "\\n"``.
Volatile display fields never enter: the digest hashes raw FILE bytes
plus the map only.

POINTER: ``{schema_version, stream_id, seq, generation_id,
completed_at, digest, bundle: "generations/gen-<seq>.json"}``.

COMMIT (called under the ``.sync.lock`` flock): seq allocation reads
the pointer if present (validated) and scans ``generations/`` for the
max seq; next is ``max(pointer.seq or 0, max bundle seq or 0) + 1``.
A corrupt/unparseable pointer, or bundles existing with no pointer,
REFUSES (never silently resets). Clock regression (``completed_at``
before the previous pointer's, or before ``started_at``) also
refuses. Durability order: bundle to a unique temp IN ``generations/``
(flush+fsync, ``os.replace``, fsync the dir); then pointer temp in
the usage dir (flush+fsync, ``os.replace``, fsync the usage dir). A
failure before the pointer rename leaves the prior generation fully
readable (an orphan bundle is harmless: the next seq skips past it).
If the usage-dir fsync AFTER the rename fails, readers can no longer
trust durability: ``INDETERMINATE`` is reported and no success is
announced. All bundles are kept (catch-up, no cleanup).

READ VIEW: opens the pointer (or the requested bundle), validates
everything, and derives rows as a PURE FUNCTION OF THE BUNDLE:
materialize the bundle files into a TemporaryDirectory and run
``collect_rows(usage_dir=tmp, pool_map=bundle.pool_map,
now=completed_at, snapshot=None)``. The view NEVER writes: no
refresh, no snapshot save, no lock acquisition that creates state.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from swarph_cli.usage import parse_time

SCHEMA_VERSION = 1
POINTER_NAME = "generation.json"
GENERATIONS_DIRNAME = "generations"
LOCK_NAME = ".sync.lock"
NOW_ENV_VAR = "SWARPH_USAGE_NOW"


def bundle_name(seq: int) -> str:
    """``generations/gen-<seq:020d>.json`` relative bundle path."""
    return f"{GENERATIONS_DIRNAME}/gen-{seq:020d}.json"


class GenerationError(Exception):
    """Any generation failure; the command layer maps it to rc 2."""


class CorruptStateError(GenerationError):
    """Pointer/bundles refuse a reset: caller returns rc 2, writes nothing."""


class ClockRegressionError(CorruptStateError):
    """The clock moved backwards: caller returns rc 2, writes nothing."""


class CommitFailedError(GenerationError):
    """Commit I/O failed before the pointer rename: caller returns rc 1."""


class IndeterminateError(GenerationError):
    """Usage-dir fsync failed AFTER the pointer rename: rc 3, INDETERMINATE."""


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
    """UTC ISO with MICROSECONDS and a Z suffix (bundle/pointer stamps)."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ── file set / digest ────────────────────────────────────────────────────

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
    """The bundle digest over raw file bytes + the map digest (see module docstring)."""
    parts = []
    for name in filenames:
        raw = blobs.get(name)
        if raw is None:
            parts.append(f"{name}\nABSENT\n0\n")
        else:
            parts.append(f"{name}\n{hashlib.sha256(raw).hexdigest()}\n{len(raw)}\n")
    parts.append(f"pool_map\n{map_digest}\n")
    return hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()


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


@contextlib.contextmanager
def locked(usage_dir):
    """Exclusive (blocking) flock over ``<usage_dir>/.sync.lock``.

    Creates the usage dir and the lock file. The lock serializes ALL
    sync paths per usage dir (refresh+push+commit) and the show
    mutations. Dry-run takes NO lock (it must perform zero writes).
    """
    directory = Path(usage_dir)
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / LOCK_NAME, "a+b") as handle:
        _flock_exclusive(handle)
        try:
            yield handle
        finally:
            _flock_release(handle)


@contextlib.contextmanager
def maybe_locked(usage_dir):
    """``locked()`` for show: fall back to unlocked when locking fails.

    Show must keep rendering when the lock cannot be acquired; the
    mutations it guards (opencode refresh, snapshot save) already
    tolerate failure individually.
    """
    try:
        with locked(usage_dir):
            yield
    except OSError:
        yield


# ── strict parsing / validation ──────────────────────────────────────────

def _loads_strict(text: str):
    def hook(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate key {key!r}")
            obj[key] = value
        return obj

    return json.loads(text, object_pairs_hook=hook)


def _read_json_strict(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise GenerationError(f"cannot read {path.name}: {exc.strerror or exc}") from exc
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


def _safe_name(name: str) -> None:
    if (not name or name.startswith(".") or "/" in name or "\\" in name
            or name in (".", "..")):
        raise GenerationError(f"unsafe bundle filename {name!r}")


def validate_pointer(data: dict) -> dict:
    """Pointer shape + self-consistency; raises GenerationError."""
    if not isinstance(data, dict):
        raise GenerationError("pointer is not a JSON object")
    if type(data.get("schema_version")) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise GenerationError(
            f"unsupported pointer schema_version {data.get('schema_version')!r}")
    stream_id = _check_str(data.get("stream_id"), "pointer stream_id")
    seq = _check_int(data.get("seq"), "pointer seq")
    if seq < 1:
        raise GenerationError("pointer seq must be >= 1")
    generation_id = _check_str(data.get("generation_id"), "pointer generation_id")
    if generation_id != f"{stream_id}:{seq}":
        raise GenerationError("pointer generation_id does not match stream_id:seq")
    completed_at = _check_str(data.get("completed_at"), "pointer completed_at")
    if parse_time(completed_at) is None:
        raise GenerationError("pointer completed_at is not a timestamp")
    digest = _check_str(data.get("digest"), "pointer digest")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise GenerationError("pointer digest is not a sha256 hex string")
    bundle = _check_str(data.get("bundle"), "pointer bundle")
    if bundle != bundle_name(seq):
        raise GenerationError("pointer bundle does not match seq")
    return data


def validate_bundle(data: dict) -> dict:
    """Bundle shape + digest + file-set proof; raises GenerationError."""
    if not isinstance(data, dict):
        raise GenerationError("bundle is not a JSON object")
    if type(data.get("schema_version")) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise GenerationError(
            f"unsupported bundle schema_version {data.get('schema_version')!r}")
    stream_id = _check_str(data.get("stream_id"), "bundle stream_id")
    seq = _check_int(data.get("seq"), "bundle seq")
    if seq < 1:
        raise GenerationError("bundle seq must be >= 1")
    generation_id = _check_str(data.get("generation_id"), "bundle generation_id")
    if generation_id != f"{stream_id}:{seq}":
        raise GenerationError("bundle generation_id does not match stream_id:seq")
    for label in ("started_at", "completed_at"):
        stamp = _check_str(data.get(label), f"bundle {label}")
        if parse_time(stamp) is None:
            raise GenerationError(f"bundle {label} is not a timestamp")
    pool_map = data.get("pool_map")
    if not isinstance(pool_map, dict) or not isinstance(pool_map.get("pools"), list):
        raise GenerationError("bundle pool_map has no pools list")
    map_digest = _check_str(data.get("pool_map_digest"), "bundle pool_map_digest")
    if map_digest != pool_map_digest(pool_map):
        raise GenerationError("bundle pool_map_digest does not match embedded pool_map")
    files = data.get("files")
    if not isinstance(files, dict):
        raise GenerationError("bundle files is not an object")
    expected = file_set(pool_map)
    if sorted(files) != expected:
        raise GenerationError("bundle file set does not match its pool_map")
    blobs: dict = {}
    for name in expected:
        _safe_name(name)
        entry = files[name]
        if not isinstance(entry, dict):
            raise GenerationError(f"bundle file {name!r} is not an object")
        if entry.get("absent") is True:
            if set(entry) != {"absent"}:
                raise GenerationError(f"bundle file {name!r} mixes absent with content")
            blobs[name] = None
            continue
        if set(entry) != {"sha256", "length", "content_b64"}:
            raise GenerationError(f"bundle file {name!r} has wrong keys")
        if type(entry["length"]) is not int or entry["length"] < 0:
            raise GenerationError(f"bundle file {name!r} length is not an integer")
        if not isinstance(entry["sha256"], str) or not isinstance(entry["content_b64"], str):
            raise GenerationError(f"bundle file {name!r} sha256/content_b64 are not strings")
        try:
            raw = base64.b64decode(entry["content_b64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise GenerationError(f"bundle file {name!r} content_b64 is not base64") from exc
        if len(raw) != entry["length"]:
            raise GenerationError(f"bundle file {name!r} length does not match content")
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise GenerationError(f"bundle file {name!r} sha256 does not match content")
        blobs[name] = raw
    digest = _check_str(data.get("digest"), "bundle digest")
    if digest != compute_digest(expected, blobs, map_digest):
        raise GenerationError("bundle digest mismatch: content does not match digest")
    return data


def check_pointer_bundle_agree(pointer: dict, bundle: dict) -> None:
    """Pointer agrees with its bundle; raises GenerationError."""
    for key in ("stream_id", "seq", "generation_id", "completed_at", "digest"):
        if pointer.get(key) != bundle.get(key):
            raise GenerationError(
                f"pointer {key} does not match bundle {key}")


# ── seq allocation / commit ──────────────────────────────────────────────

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


def scan_bundle_seqs(usage_dir) -> list:
    """Seq numbers of ``generations/gen-*.json`` files present on disk."""
    generations = Path(usage_dir) / GENERATIONS_DIRNAME
    try:
        entries = list(generations.iterdir())
    except OSError:
        return []
    seqs = []
    for path in entries:
        if path.is_file():
            seq = _bundle_seq_from_name(path)
            if seq is not None:
                seqs.append(seq)
    return sorted(seqs)


def read_pointer(usage_dir) -> "dict | None":
    """Validated pointer, or None when no pointer file exists."""
    path = Path(usage_dir) / POINTER_NAME
    if not path.is_file():
        return None
    try:
        data = _read_json_strict(path)
    except GenerationError as exc:
        raise CorruptStateError(
            f"generation state corrupt; refusing to reset ({POINTER_NAME} {exc})") from exc
    try:
        return validate_pointer(data)
    except GenerationError as exc:
        raise CorruptStateError(
            f"generation state corrupt; refusing to reset ({POINTER_NAME} {exc})") from exc


def check_syncable(usage_dir) -> "dict | None":
    """Fail-fast gate for sync: corrupt pointer or orphan bundles refuse.

    Returns the validated pointer (or None when fresh). Raises
    CorruptStateError (caller: rc 2, no refresh, no push, no commit).
    """
    pointer = read_pointer(usage_dir)
    seqs = scan_bundle_seqs(usage_dir)
    if pointer is None and seqs:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundles exist but {POINTER_NAME} is missing)")
    return pointer


def _fsync_dir(directory: Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(directory: Path, target_name: str, payload: bytes) -> None:
    """Temp file + flush + fsync + rename into place (caller fsyncs dir)."""
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, directory / target_name)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def commit(usage_dir, pool_map: dict, started_at: datetime) -> dict:
    """Commit one generation; returns the pointer dict.

    Caller holds ``locked(usage_dir)``. Raises CorruptStateError /
    ClockRegressionError (rc 2), CommitFailedError (rc 1),
    IndeterminateError (rc 3, INDETERMINATE after the pointer rename).
    """
    directory = Path(usage_dir)
    pointer = read_pointer(usage_dir)
    seqs = scan_bundle_seqs(usage_dir)
    if pointer is None and seqs:
        raise CorruptStateError(
            "generation state corrupt; refusing to reset "
            f"(bundles exist but {POINTER_NAME} is missing)")
    previous_seq = pointer["seq"] if pointer else 0
    previous_completed = parse_time(pointer["completed_at"]) if pointer else None
    stream_id = pointer["stream_id"] if pointer else uuid.uuid4().hex
    seq = max(previous_seq, max(seqs) if seqs else 0) + 1

    completed = now()
    if completed < started_at:
        raise ClockRegressionError(
            "generation state corrupt; refusing to reset "
            "(completed_at is before started_at: clock regression)")
    if previous_completed is not None and completed < previous_completed:
        raise ClockRegressionError(
            "generation state corrupt; refusing to reset "
            "(completed_at is before the previous generation: clock regression)")

    names = file_set(pool_map)
    map_digest = pool_map_digest(pool_map)
    blobs: dict = {}
    for name in names:
        path = directory / name
        try:
            blobs[name] = path.read_bytes()
        except FileNotFoundError:
            blobs[name] = None
        except OSError as exc:
            raise CommitFailedError(
                f"generation commit failed: cannot read {name}: "
                f"{exc.strerror or exc}") from exc

    files = {}
    for name in names:
        raw = blobs[name]
        if raw is None:
            files[name] = {"absent": True}
        else:
            files[name] = {"sha256": hashlib.sha256(raw).hexdigest(),
                           "length": len(raw),
                           "content_b64": base64.b64encode(raw).decode("ascii")}

    bundle = {
        "schema_version": SCHEMA_VERSION,
        "stream_id": stream_id,
        "seq": seq,
        "generation_id": f"{stream_id}:{seq}",
        "started_at": iso_us(started_at),
        "completed_at": iso_us(completed),
        "pool_map_digest": map_digest,
        "pool_map": pool_map,
        "files": files,
        "digest": compute_digest(names, blobs, map_digest),
    }
    generations = directory / GENERATIONS_DIRNAME
    try:
        _write_atomic(generations, f"gen-{seq:020d}.json",
                      (json.dumps(bundle, indent=2) + "\n").encode("utf-8"))
    except OSError as exc:
        raise CommitFailedError(
            f"generation commit failed: cannot write bundle: {exc}") from exc
    try:
        _fsync_dir(generations)
    except OSError as exc:
        raise CommitFailedError(
            f"generation commit failed: cannot fsync {GENERATIONS_DIRNAME}: {exc}") from exc

    pointer_doc = {
        "schema_version": SCHEMA_VERSION,
        "stream_id": stream_id,
        "seq": seq,
        "generation_id": f"{stream_id}:{seq}",
        "completed_at": iso_us(completed),
        "digest": bundle["digest"],
        "bundle": bundle_name(seq),
    }
    try:
        _write_atomic(directory, POINTER_NAME,
                      (json.dumps(pointer_doc, indent=2) + "\n").encode("utf-8"))
    except OSError as exc:
        raise CommitFailedError(
            f"generation commit failed: cannot write {POINTER_NAME}: {exc}") from exc
    try:
        _fsync_dir(directory)
    except OSError as exc:
        raise IndeterminateError(
            f"INDETERMINATE: generation {pointer_doc['generation_id']} "
            f"renamed but the usage dir fsync failed: {exc}") from exc
    return pointer_doc


# ── read view ────────────────────────────────────────────────────────────

def load_committed(usage_dir, *, seq=None, generation_id=None):
    """(pointer-or-None, bundle) for the read view; raises GenerationError.

    Default: open the pointer, then its bundle, and cross-check them.
    ``seq``/``generation_id``: open that bundle directly (catch-up reads
    of older generations need no pointer agreement).
    """
    directory = Path(usage_dir)
    if seq is not None and generation_id is not None:
        raise GenerationError("--seq and --id are mutually exclusive")
    if seq is not None:
        if type(seq) is not int or seq < 1:
            raise GenerationError(f"no committed generation with seq {seq!r}")
        path = directory / bundle_name(seq)
        if not path.is_file():
            raise GenerationError(f"no committed generation with seq {seq}")
        return None, validate_bundle(_read_json_strict(path))
    if generation_id is not None:
        if not isinstance(generation_id, str) or not generation_id:
            raise GenerationError("no committed generation with that id")
        for found in sorted(scan_bundle_seqs(directory)):
            path = directory / bundle_name(found)
            try:
                data = _read_json_strict(path)
            except GenerationError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("generation_id") != generation_id:
                continue
            # The requested bundle names itself as the match: validate it
            # fully and report the real cause (never "not found").
            return None, validate_bundle(data)
        raise GenerationError(f"no committed generation {generation_id!r}")
    pointer = read_pointer(directory)
    if pointer is None:
        raise GenerationError("no committed generation")
    bundle = validate_bundle(_read_json_strict(directory / pointer["bundle"]))
    check_pointer_bundle_agree(pointer, bundle)
    return pointer, bundle


def derive_rows(bundle: dict) -> list:
    """Rows as a PURE FUNCTION OF THE BUNDLE (never touches live state).

    Materializes the bundle files into a TemporaryDirectory and runs
    ``collect_rows(usage_dir=tmp, pool_map=bundle.pool_map,
    now=completed_at, snapshot=None)``. Reads nothing outside the
    bundle; writes nowhere.
    """
    from swarph_cli.usage import collect_rows

    completed_at = parse_time(bundle["completed_at"])
    with tempfile.TemporaryDirectory(prefix="swarph-generation-") as tmp:
        tmpdir = Path(tmp)
        for name, entry in bundle["files"].items():
            if entry.get("absent") is True:
                continue
            target = tmpdir / name
            if Path(name).name != name or target.parent != tmpdir:
                raise GenerationError(f"unsafe bundle filename {name!r}")
            target.write_bytes(base64.b64decode(entry["content_b64"]))
        return collect_rows(usage_dir=tmpdir, pool_map=bundle["pool_map"],
                            now=completed_at, snapshot=None)


def list_generations(usage_dir) -> tuple:
    """(payload, has_invalid): every bundle, validated cheaply (parse+digest).

    Corrupt bundles are reported in an ``"invalid"`` list (the payload
    still prints; the caller returns rc 2). ``"gaps"`` holds seqs in
    ``1..max`` with no bundle file.
    """
    directory = Path(usage_dir)
    pointer = None
    try:
        pointer = read_pointer(directory)
    except GenerationError:
        pointer = None
    entries = []
    invalid = []
    for seq in scan_bundle_seqs(directory):
        path = directory / bundle_name(seq)
        try:
            bundle = validate_bundle(_read_json_strict(path))
        except GenerationError as exc:
            invalid.append({"seq": seq, "path": bundle_name(seq),
                            "error": str(exc)})
            continue
        entries.append({"seq": bundle["seq"],
                        "generation_id": bundle["generation_id"],
                        "completed_at": bundle["completed_at"],
                        "digest": bundle["digest"]})
    entries.sort(key=lambda e: e["seq"])
    present = {e["seq"] for e in entries} | {i["seq"] for i in invalid}
    top = max(present) if present else 0
    gaps = [n for n in range(1, top + 1) if n not in present]
    stream_id = None
    if pointer is not None:
        stream_id = pointer["stream_id"]
    elif entries:
        stream_id = entries[0]["generation_id"].partition(":")[0]
    return ({"stream_id": stream_id, "generations": entries,
             "gaps": gaps, "invalid": invalid}, bool(invalid))
