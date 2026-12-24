"""Card #2126 — `swarph usage sync` commits an atomic generation record.

Drives the REAL CLI (`python -m swarph_cli usage ... --state-root <tmp>`
via subprocess) for every pin: one SQLite generations.db transaction
under the usage state dir, serialized+durable protocol, strictly
read-only `swarph usage generation` view. A fake Codex sessions dir (a
rollout with a rate_limits event), a fake opencode timer file,
SWARPH_USAGE_NOW fake clock, and a tiny local HTTP stub for the roster
push. The roster is unconfigured (disabled) by default; HOME points at
an empty dir so the real `muse` binary is never found and the real
~/.codex is never read.

Store terms: the retired file store (generation.json manifest,
generations/ bundles, committed.log) is GONE — corruption cases go
through the sqlite3 module in-test, and legacy markers refuse with a
dedicated message.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from swarph_cli.usage import generation as gen  # noqa: E402


def _system_provides_generations() -> bool:
    """Load the probe by path. CI collects tests without a ``tests`` package."""
    fn = getattr(_system_provides_generations, "_fn", None)
    if fn is None:
        import importlib.util
        path = Path(__file__).resolve().parent / "system_generations.py"
        spec = importlib.util.spec_from_file_location("_system_generations_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fn = module.system_provides_generations
        _system_provides_generations._fn = fn
    return fn()

# These tests do not commit a generation, so they still run where this
# system cannot open and fsync a directory and take a file lock. Everything
# else in this file is the generation commit, which that system does not
# provide. The decision is that probe, not generations_supported().
_RUNS_WITHOUT_GENERATIONS = {
    "test_dry_run_writes_no_generation_files",
    "test_sync_loads_pool_map_once",
    "test_record_shapes_reject_unknown_and_mixed_fields",
    "test_unsupported_platform_legacy_sync_and_view_refuse",
    "test_collect_rows_in_memory_performs_no_usage_file_io",
    "test_generation_help_documents_unsupported_recovery",
    "test_reserved_and_hidden_pool_names_refused",
    "test_canonical_rejects_non_json_cleanly",
    "test_negative_huge_stale_after_hours_refuses_cleanly",
    "test_retired_restore_flags_error_with_no_state_change",
    "test_product_generation_support_matches_the_system",
}


@pytest.fixture(autouse=True)
def _skip_where_generations_are_not_provided(request):
    if _system_provides_generations():
        return
    base = getattr(request.node, "originalname", None) or request.node.name.split("[", 1)[0]
    if base in _RUNS_WITHOUT_GENERATIONS:
        return
    pytest.skip(
        "usage generation commit needs a directory that can be opened and "
        "fsynced and a working file lock; on this system swarph usage sync "
        "keeps the pre-generation refresh and push and commits nothing"
    )


def test_product_generation_support_matches_the_system():
    """Never skipped. A false product answer fails where the system can commit."""
    assert gen.generations_supported() is _system_provides_generations()

SRC = str(Path(__file__).resolve().parents[1] / "src")
GEN_LINE = re.compile(
    r"swarph usage sync: generation (\S+) seq (\d+) "
    r"completed_at (\S+) digest ([0-9a-f]+)")
GEN_VIEW = re.compile(
    r"swarph usage generation (\S+) seq (\d+) "
    r"completed_at (\S+) digest ([0-9a-f]+)")


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _base_env(home: Path, extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env["HOME"] = str(home)
    # A directory that is never created: shutil.which("muse") must not
    # find the real binary installed on the scheduling host (a found but
    # failing binary is a failed acquisition, rc 1). sys.executable is
    # absolute, so the CLI itself needs no PATH.
    env["PATH"] = str(Path(home) / "no-bin")
    path_entries = [p for p in sys.path if p]
    env["PYTHONPATH"] = os.pathsep.join([SRC] + path_entries)
    for key in ("MESH_GATEWAY_URL", "MESH_GATEWAY_TOKEN", "SWARPH_SELF",
                "SWARPH_STATE_ROOT", "SWARPH_OPENCODE_USAGE_FILE",
                "SWARPH_USAGE_NOW", "PYTHONUSERBASE"):
        env.pop(key, None)
    if extra:
        env.update(extra)
    return env


def _cli(*argv: str, state_root: Path, home: Path,
         extra_env: dict | None = None, timeout: int = 120,
         cwd: Path | None = None):
    return subprocess.run(
        [sys.executable, "-m", "swarph_cli", "usage",
         *argv, "--state-root", str(state_root)],
        capture_output=True, text=True, timeout=timeout,
        env=_base_env(home, extra_env),
        cwd=str(cwd) if cwd is not None else None)


def _sync(state_root: Path, home: Path, sessions: Path, *,
          now: str | None = None, gateway: str | None = None,
          token: bool = False, as_json: bool = False,
          dry_run: bool = False, opencode_file: Path | None = None,
          path_prefix: str | None = None, cwd: Path | None = None,
          token_file: Path | None = None):
    extra: dict = {}
    if now is not None:
        extra["SWARPH_USAGE_NOW"] = now
    if token:
        extra["MESH_GATEWAY_TOKEN"] = "test-token"
    if path_prefix is not None:
        extra["PATH"] = path_prefix + os.pathsep + str(Path(home) / "no-bin")
    argv = ["sync", "--codex-sessions", str(sessions), "--as", "testcell"]
    if gateway is not None:
        argv += ["--gateway", gateway]
    if opencode_file is not None:
        argv += ["--opencode-file", str(opencode_file)]
    if token_file is not None:
        argv += ["--token-file", str(token_file)]
    if as_json:
        argv += ["--json"]
    if dry_run:
        argv += ["--dry-run"]
    return _cli(*argv, state_root=state_root, home=home, extra_env=extra,
                cwd=cwd)


def _generation(state_root: Path, home: Path, *extra_argv: str,
                now: str | None = None):
    extra = {"SWARPH_USAGE_NOW": now} if now is not None else None
    return _cli("generation", *extra_argv, state_root=state_root,
                home=home, extra_env=extra)


def _show(state_root: Path, home: Path, sessions: Path, *extra_argv: str,
          opencode_file: Path | None = None):
    argv = ["show", "--codex-sessions", str(sessions)]
    if opencode_file is not None:
        argv += ["--opencode-file", str(opencode_file)]
    argv += list(extra_argv)
    return _cli(*argv, state_root=state_root, home=home)


# ── fixtures ─────────────────────────────────────────────────────────────

def _rate_limits_event(*, used_weekly: float, resets_epoch: int,
                       used_5h: float | None = None,
                       timestamp: str) -> str:
    rate_limits: dict = {
        "primary": {"used_percent": used_weekly, "window_minutes": 10080,
                    "resets_at": resets_epoch},
        "secondary": None,
    }
    if used_5h is not None:
        rate_limits["secondary"] = {"used_percent": used_5h,
                                    "window_minutes": 300,
                                    "resets_at": resets_epoch}
    payload = {"type": "token_count",
               "payload": {"rate_limits": rate_limits}}
    return json.dumps({"timestamp": timestamp, **payload})


def _write_rollout(sessions: Path, timestamp_iso: str,
                   resets_epoch: int) -> Path:
    sessions.mkdir(parents=True, exist_ok=True)
    target = sessions / "rollout-2026-01-01T00-00-00-gen.jsonl"
    target.write_text(_rate_limits_event(
        used_weekly=42.0, resets_epoch=resets_epoch, used_5h=18.0,
        timestamp=timestamp_iso) + "\n", encoding="utf-8")
    moment = datetime.now(timezone.utc).timestamp()
    os.utime(target, (moment, moment))
    return target


def _write_openai(usage_dir: Path, read_at_iso: str, resets_iso: str) -> Path:
    usage_dir.mkdir(parents=True, exist_ok=True)
    target = usage_dir / "openai.json"
    target.write_text(json.dumps({
        "provider": "openai", "source": "test", "read_at": read_at_iso,
        "windows": {"week": {"used_percentage": 40.0,
                             "resets_at": resets_iso},
                    "5h": {"used_percentage": 12.0,
                           "resets_at": resets_iso}}}),
        encoding="utf-8")
    return target


def _write_timer(path: Path, read_at_iso: str, resets_iso: str,
                 percent: float = 12.5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "provider": "opencode", "source": "test",
        "read_at": read_at_iso,
        "response": {"usage": {
            "rolling": {"status": "ok", "percent": percent,
                        "resetsAt": resets_iso},
            "weekly": {"status": "ok", "percent": 46.0,
                       "resetsAt": resets_iso},
            "monthly": {"status": "ok", "percent": 75.0,
                        "resetsAt": resets_iso}}}}), encoding="utf-8")
    return path


def _start_gateway(mode: str = "ok"):
    """Tiny local HTTP stub: records PUTs, answers 200 ({}) or 500."""
    puts: list = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):  # noqa: N802 - http.server naming
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except ValueError:
                payload = None
            puts.append({"path": self.path, "body": payload,
                         "auth": self.headers.get("Authorization")})
            if mode == "fail":
                self._answer(500, b'{"detail": "boom"}')
            else:
                self._answer(200, b"{}")

        def log_message(self, *args) -> None:  # silence the stub
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    return server, thread, puts, url


def _stop_gateway(server) -> None:
    server.shutdown()
    server.server_close()


def _tree_snapshot(root: Path) -> dict:
    """{relative path: sha256 of bytes} for the whole state tree."""
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            out[str(path.relative_to(root))] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return out


def _db_path(state_root: Path) -> Path:
    return state_root / "usage" / "generations.db"


def _db_connect(state_root: Path):
    return sqlite3.connect(str(_db_path(state_root)))


def _db_connect_ro(state_root: Path):
    """Read-only open (plain mode=ro, never immutable): test readback."""
    uri = ("file:" + str(_db_path(state_root)).replace("?", "%3F")
           + "?mode=ro")
    return sqlite3.connect(uri, uri=True)


def _latest_seq(state_root: Path) -> int:
    with contextlib.closing(_db_connect_ro(state_root)) as conn:
        row = conn.execute(
            "SELECT max(seq) FROM generations").fetchone()
    return row[0]


def _stream_id(state_root: Path) -> str:
    with contextlib.closing(_db_connect_ro(state_root)) as conn:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='stream_id'").fetchone()
    return row[0]


def _generation_count(state_root: Path) -> int:
    with contextlib.closing(_db_connect_ro(state_root)) as conn:
        return conn.execute("SELECT count(*) FROM generations").fetchone()[0]


def _db_exec(state_root: Path, sql: str, args=()) -> None:
    """Direct SQLite tampering in-test (corruption pins)."""
    with contextlib.closing(_db_connect(state_root)) as conn:
        conn.execute(sql, args)
        conn.commit()


def _read_bundle(state_root: Path, seq: int) -> dict:
    """The committed generation bundle, assembled from the store."""
    _entry, bundle = gen.load_committed(state_root / "usage", seq=seq)
    return bundle


def _hand_digest(bundle: dict) -> str:
    """Recompute the content digest exactly per the module docstring."""
    names = sorted(bundle["files"])
    parts = []
    for name in names:
        entry = bundle["files"][name]
        state = entry["state"]
        assert state in ("present", "absent", "invalid", "unreadable"), name
        if state in ("absent", "unreadable"):
            parts.append(f"{name}\nABSENT\n0\n")
        else:
            raw = base64.b64decode(entry["content_b64"])
            assert len(raw) == entry["length"], name
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"], name
            parts.append(f"{name}\n{entry['sha256']}\n{entry['length']}\n")
    map_digest = hashlib.sha256(json.dumps(
        bundle["pool_map"], sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    assert map_digest == bundle["pool_map_digest"]
    parts.append(f"pool_map\n{map_digest}\n")
    return hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()


def _db_resign(state_root: Path, seq: int, transform) -> dict:
    """Apply transform(bundle) and re-sign the stored row (DB terms).

    Loads the assembled bundle, applies the transform, recomputes the
    content and record digests, and UPDATEs the generation row — the
    store-level equivalent of the old re-sign helper.
    """
    usage_dir = state_root / "usage"
    _entry, bundle = gen.load_committed(usage_dir, seq=seq)
    bundle = transform(bundle)
    content = _hand_digest(bundle)
    entries = {}
    for name, record in list(bundle["files"].items()
                             ) + list(bundle["inputs"].items()):
        state = record.get("state")
        if state == "invalid":
            reason = record.get("invalid")
        elif state == "unreadable":
            reason = record.get("unreadable")
        else:
            reason = None
        entries[name] = (record["kind"], state,
                         record.get("sha256"), record.get("length"),
                         reason)
    body = gen._record_body(
        stream_id=bundle["stream_id"],
        generation_id=bundle["generation_id"],
        started_at=bundle["started_at"],
        completed_at=bundle["completed_at"],
        prev_record_digest=bundle["prev_record_digest"],
        pool_map_digest=bundle["pool_map_digest"],
        pool_map=bundle["pool_map"], file_entries=entries,
        content_digest=content)
    record_digest = gen.record_digest_of(body)
    _db_exec(state_root,
             "UPDATE generations SET started_at=?, completed_at=?,"
             " content_digest=?, record_digest=?, pool_map_digest=?,"
             " pool_map_json=? WHERE seq=?",
             (bundle["started_at"], bundle["completed_at"], content,
              record_digest, bundle["pool_map_digest"],
              json.dumps(bundle["pool_map"], sort_keys=True,
                         separators=(",", ":")), seq))
    return bundle


# ── pin 1: success commits; view rows match show rows ────────────────────

def test_success_commits_bundle_and_view_matches_show(
        tmp_path: Path):
    """Codex-rollout sync commits seq 1; digest verifies by hand-recompute.

    The stdout generation tuple matches the stored row+bundle, and the
    generation view rows match `show --json` rows for the same inputs
    modulo the wall-clock floats (show derives at wall time, the view
    at completed_at — see _rows_without_clock).

    (Adapted for the SQLite store: generations.db holds one row plus
    file rows; the bundle carries content_digest, record_digest and
    the prev_record_digest chain.)
    """
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    sessions = tmp_path / "sessions"
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = t0.strftime("%Y-%m-%dT%H:%M:%SZ")
    read_at = _iso(t0 - timedelta(hours=2))
    resets = _iso(t0 + timedelta(hours=720))
    resets_epoch = int((t0 + timedelta(hours=720)).timestamp())
    _write_rollout(sessions, read_at, resets_epoch)
    timer = _write_timer(tmp_path / "timer.json", read_at, resets)

    proc = _sync(state_root, home, sessions, now=now_iso,
                 opencode_file=timer)
    assert proc.returncode == 0, proc.stderr
    match = GEN_LINE.search(proc.stdout)
    assert match, proc.stdout
    generation_id, seq, completed_at, digest = (
        match.group(1), int(match.group(2)), match.group(3), match.group(4))
    assert seq == 1
    assert completed_at == now_iso.replace("Z", ".000000Z")

    usage_dir = state_root / "usage"
    assert _db_path(state_root).is_file()
    assert _stream_id(state_root) == generation_id.partition(":")[0]
    assert _latest_seq(state_root) == 1
    assert _generation_count(state_root) == 1
    bundle = _read_bundle(state_root, 1)
    assert bundle["schema_version"] == 4
    assert bundle["generation_id"] == generation_id
    assert bundle["seq"] == seq == 1
    assert bundle["completed_at"] == completed_at
    assert bundle["content_digest"] == digest
    assert bundle["prev_record_digest"] is None
    assert bundle["inputs"] == {"xai-key-map.json": {"kind": "input",
                                                    "state": "absent"}}
    assert _hand_digest(bundle) == digest

    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    view_doc = json.loads(view.stdout)
    show = _show(state_root, home, sessions, "--json",
                 opencode_file=timer)
    assert show.returncode == 0, show.stderr
    show_doc = json.loads(show.stdout)
    assert view_doc["generation"]["generation_id"] == generation_id
    # Clock-parity exclusion route (see _rows_without_clock): show
    # derives at wall time, the view at completed_at.
    assert (_rows_without_clock(view_doc["rows"])
            == _rows_without_clock(show_doc["rows"]))

    table = _generation(state_root, home)
    assert table.returncode == 0, table.stderr
    header = GEN_VIEW.search(table.stdout)
    assert header and header.group(1) == generation_id


# ── pin 1b: --json sync ends with the exact generation tuple ────────────

def test_json_sync_last_line_is_the_generation_tuple(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    proc = _sync(state_root, home, tmp_path / "nosessions", as_json=True)
    assert proc.returncode == 0, proc.stderr
    last = proc.stdout.strip().splitlines()[-1]
    doc = json.loads(last)
    # Adapted: the tuple carries the record chain digest and the
    # canonical ABSOLUTE roots (never the relative CLI spelling).
    assert set(doc) == {"generation_id", "seq", "completed_at",
                        "digest", "record_digest", "state_root",
                        "usage_dir"}
    bundle = _read_bundle(state_root, 1)
    assert doc["generation_id"] == bundle["generation_id"]
    assert doc["seq"] == bundle["seq"] == 1
    assert doc["completed_at"] == bundle["completed_at"]
    assert doc["digest"] == bundle["content_digest"]
    assert doc["record_digest"] == bundle["record_digest"]
    assert doc["state_root"] == str(state_root.resolve())
    assert doc["usage_dir"] == str((state_root.resolve() / "usage"))
    # The text generation line carries the same absolute roots.
    assert f"state_root {state_root.resolve()} " in proc.stdout
    assert f"usage_dir {state_root.resolve() / 'usage'}" in proc.stdout

    dry = _sync(state_root, home, tmp_path / "nosessions", as_json=True,
                dry_run=True)
    assert dry.returncode == 0, dry.stderr
    null_doc = json.loads(dry.stdout.strip().splitlines()[-1])
    assert null_doc == {"generation_id": None, "reason": "dry-run"}


# ── pin 2: dry-run writes nothing ────────────────────────────────────────

def test_dry_run_writes_no_generation_files(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    proc = _sync(state_root, home, tmp_path / "nosessions", dry_run=True)
    assert proc.returncode == 0, proc.stderr
    assert "dry-run" in proc.stdout
    assert not _db_path(state_root).exists()
    assert not (usage_dir / ".sync.lock").exists()

    # Historic behaviour: an unreadable pool map fails even a dry-run.
    (usage_dir / ".pools.local.json").write_text("{nope", encoding="utf-8")
    bad = _sync(state_root, home, tmp_path / "nosessions", dry_run=True,
                as_json=True)
    assert bad.returncode == 1, bad.stderr
    assert "pool map unreadable" in bad.stderr
    assert json.loads(bad.stdout.strip().splitlines()[-1]) == {
        "generation_id": None, "reason": "pool map unreadable"}
    assert not _db_path(state_root).exists()


# ── pin 3: failed PUT => rc 1, no new generation ─────────────────────────

def test_failed_put_returns_1_and_keeps_prior_generation(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    server, _thread, puts, url = _start_gateway("ok")
    try:
        first = _sync(state_root, home, tmp_path / "nosessions",
                      gateway=url, token=True)
        assert first.returncode == 0, first.stderr
        assert puts, "expected at least one roster PUT for the fresh pool"
        assert GEN_LINE.search(first.stdout), first.stdout
    finally:
        _stop_gateway(server)

    failing, _thread2, _puts2, url2 = _start_gateway("fail")
    try:
        second = _sync(state_root, home, tmp_path / "nosessions",
                       gateway=url2, token=True)
        assert second.returncode == 1, (second.stdout, second.stderr)
        assert "roster push failed" in second.stderr
        assert not GEN_LINE.search(second.stdout), second.stdout
    finally:
        _stop_gateway(failing)

    assert _latest_seq(state_root) == 1
    assert _generation_count(state_root) == 1
    view = _generation(state_root, home)
    assert view.returncode == 0, view.stderr
    assert GEN_VIEW.search(view.stdout)


# ── pin 4: unconfigured push commits ─────────────────────────────────────

def test_unconfigured_push_still_commits(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, proc.stderr
    assert "roster push skipped" in proc.stderr
    match = GEN_LINE.search(proc.stdout)
    assert match and int(match.group(2)) == 1
    assert _latest_seq(state_root) == 1


# ── pin 5: identical second sync => seq+1, same digest, --seq reads old ──

def test_identical_second_sync_bumps_seq_with_same_digest(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    read_at = _iso(t0 - timedelta(minutes=30))
    resets = _iso(t0 + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    fixed_now = t0.strftime("%Y-%m-%dT%H:%M:%SZ")

    first = _sync(state_root, home, tmp_path / "nosessions", now=fixed_now)
    second = _sync(state_root, home, tmp_path / "nosessions", now=fixed_now)
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    first_match = GEN_LINE.search(first.stdout)
    second_match = GEN_LINE.search(second.stdout)
    assert first_match and second_match
    assert int(first_match.group(2)) == 1
    assert int(second_match.group(2)) == 2
    first_stream = first_match.group(1).partition(":")[0]
    second_stream = second_match.group(1).partition(":")[0]
    assert first_stream == second_stream, "same stream_id"
    assert first_match.group(1) == f"{first_stream}:1"
    assert second_match.group(1) == f"{second_stream}:2"
    assert first_match.group(4) == second_match.group(4), "same digest"

    one, two = _read_bundle(state_root, 1), _read_bundle(state_root, 2)
    assert one["prev_record_digest"] is None
    assert two["prev_record_digest"] == one["record_digest"]
    assert _hand_digest(one) == _hand_digest(two) == first_match.group(4)

    old = _generation(state_root, home, "--seq", "1", "--json")
    assert old.returncode == 0, old.stderr
    old_doc = json.loads(old.stdout)
    assert old_doc["generation"]["seq"] == 1
    assert old_doc["generation"]["generation_id"] == first_match.group(1)


# ── pin 6: two simultaneous syncs serialize ───────────────────────────────

def test_two_simultaneous_syncs_serialize(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    server, _thread, _puts, url = _start_gateway("ok")
    try:
        env = _base_env(home, {"MESH_GATEWAY_TOKEN": "test-token"})
        argv = [sys.executable, "-m", "swarph_cli", "usage", "sync",
                "--codex-sessions", str(tmp_path / "nosessions"),
                "--as", "testcell", "--gateway", url,
                "--state-root", str(state_root)]
        first_proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env)
        second_proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env)
        first_out, first_err = first_proc.communicate(timeout=180)
        second_out, second_err = second_proc.communicate(timeout=180)
        assert first_proc.returncode == 0, first_err
        assert second_proc.returncode == 0, second_err
    finally:
        _stop_gateway(server)

    first_match = GEN_LINE.search(first_out)
    second_match = GEN_LINE.search(second_out)
    assert first_match and second_match, (first_out, second_out)
    seqs = sorted([int(first_match.group(2)), int(second_match.group(2))])
    assert seqs == [1, 2], (first_out, second_out)
    assert _latest_seq(state_root) == 2
    # WAL serializes the writers (BEGIN IMMEDIATE + 30s busy timeout):
    # both rows are valid and chained.
    assert _hand_digest(_read_bundle(state_root, 1))
    assert _hand_digest(_read_bundle(state_root, 2))
    assert (_read_bundle(state_root, 2)["prev_record_digest"]
            == _read_bundle(state_root, 1)["record_digest"])


# ── pin 7: held .sync.lock blocks sync ────────────────────────────────────

def test_held_lock_blocks_sync(tmp_path: Path):
    fcntl = pytest.importorskip("fcntl", reason="POSIX flock only")
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True)
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    lock_path = usage_dir / ".sync.lock"
    lock_path.write_bytes(b"")
    holder = open(lock_path, "r+b")  # noqa: PTH123 - fd must stay open
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        env = _base_env(home)
        argv = [sys.executable, "-m", "swarph_cli", "usage", "sync",
                "--codex-sessions", str(tmp_path / "nosessions"),
                "--as", "testcell", "--state-root", str(state_root)]
        started = time.monotonic()
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=env)
        try:
            time.sleep(2.5)
            assert proc.poll() is None, "sync finished without the lock"
            fcntl.flock(holder, fcntl.LOCK_UN)
            out, err = proc.communicate(timeout=180)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        elapsed = time.monotonic() - started
        assert proc.returncode == 0, err
        assert elapsed >= 2.0, "sync did not wait for the lock"
        assert GEN_LINE.search(out), out
        assert _latest_seq(state_root) == 1
    finally:
        holder.close()


# ── pin 8: clock rollback refuses (zero skew: as future evidence) ─────────

def test_clock_rollback_refuses_as_future(tmp_path: Path):
    # Adapted for the SQLite store: the reader allows ZERO skew, so even
    # a small rollback refuses at the sync gate — the previous
    # generation's completed_at is in the reader's future, and future
    # evidence is never admitted.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    t2 = datetime.now(timezone.utc).replace(microsecond=0)
    t1 = t2 - timedelta(seconds=60)

    first = _sync(state_root, home, tmp_path / "nosessions",
                  now=t2.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert first.returncode == 0, first.stderr
    rolled = _sync(state_root, home, tmp_path / "nosessions",
                   now=t1.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert rolled.returncode == 2, (rolled.stdout, rolled.stderr)
    assert "future" in rolled.stderr.lower(), rolled.stderr
    assert not GEN_LINE.search(rolled.stdout), rolled.stdout
    assert _latest_seq(state_root) == 1


def test_big_rollback_refuses_as_future(tmp_path: Path):
    # A rollback beyond any window refuses at the check_syncable gate:
    # the previous generation's completed_at is in the reader's future.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    t2 = datetime.now(timezone.utc).replace(microsecond=0)
    t1 = t2 - timedelta(hours=1)

    first = _sync(state_root, home, tmp_path / "nosessions",
                  now=t2.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert first.returncode == 0, first.stderr
    rolled = _sync(state_root, home, tmp_path / "nosessions",
                   now=t1.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert rolled.returncode == 2, (rolled.stdout, rolled.stderr)
    assert "future" in rolled.stderr.lower(), rolled.stderr
    assert not GEN_LINE.search(rolled.stdout), rolled.stdout
    assert _latest_seq(state_root) == 1


# ── pin 9: store corruption refuses everywhere (whole-read rc 2) ─────────

def _seeded_state(tmp_path: Path, **kwargs):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions", **kwargs)
    assert proc.returncode == 0, proc.stderr
    return state_root, home, usage_dir


def _assert_refuses_everywhere(state_root: Path, home: Path,
                               *, sync_message: str | None = None) -> None:
    """View, --list, --seq and the next sync all refuse rc 2 (SQLite)."""
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "Traceback" not in view.stderr, view.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    assert "Traceback" not in listing.stderr, listing.stderr
    by_seq = _generation(state_root, home, "--seq", "1")
    assert by_seq.returncode == 2, by_seq.stdout
    blocked = _sync(state_root, home, tmp_path_nosessions(state_root))
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "Traceback" not in blocked.stderr, blocked.stderr
    assert "refusing to reset" in blocked.stderr, blocked.stderr
    if sync_message is not None:
        assert sync_message in blocked.stderr, blocked.stderr
    assert not GEN_LINE.search(blocked.stdout), blocked.stdout


def tmp_path_nosessions(state_root: Path) -> Path:
    # The sessions dir lives next to the state dir in every test.
    return state_root.parent / "nosessions"


def test_deleted_middle_row_refuses_everywhere(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    assert _latest_seq(state_root) == 2
    _db_exec(state_root,
             "DELETE FROM generation_files WHERE seq=1")
    _db_exec(state_root, "DELETE FROM generations WHERE seq=1")
    _assert_refuses_everywhere(state_root, home,
                               sync_message="dense 1..latest")


def test_deleted_latest_row_refuses_everywhere(tmp_path: Path):
    # Deleting the latest row leaves a dense 1..1 prefix — but
    # sqlite_sequence still pins the high-water mark, so the stream
    # cannot silently restart over the deletion.
    state_root, home, _usage = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    _db_exec(state_root,
             "DELETE FROM generation_files WHERE seq=2")
    _db_exec(state_root, "DELETE FROM generations WHERE seq=2")
    _assert_refuses_everywhere(state_root, home,
                               sync_message="deleted")


def test_updated_blob_refuses_everywhere(tmp_path: Path):
    # The tamper covers its per-file tracks (content, sha256, length all
    # rewritten together), so only the name-bound content digest
    # recompute can catch it.
    import hashlib as _hashlib
    state_root, home, _usage = _seeded_state(tmp_path)
    with contextlib.closing(_db_connect(state_root)) as conn:
        (content,) = conn.execute(
            "SELECT content FROM generation_files WHERE seq=1"
            " AND kind='pool' AND name='openai.json'").fetchone()
        forged = bytes(content) + b"\x00"
        conn.execute(
            "UPDATE generation_files SET content=?, sha256=?, length=?"
            " WHERE seq=1 AND kind='pool' AND name='openai.json'",
            (forged, _hashlib.sha256(forged).hexdigest(), len(forged)))
        conn.commit()
    _assert_refuses_everywhere(state_root, home,
                               sync_message="digest")


def test_swapped_blobs_refuses_everywhere(tmp_path: Path):
    # Swap two present files' (content, sha256, length): the name-bound
    # content digest recompute catches this. The opencode side needs an
    # EXPLICIT fake timer: the seeded state alone carries no timer, so
    # without one a clean environment has no opencode.json at all.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    timer = _write_timer(tmp_path / "timer.json", read_at, resets)
    seed = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert seed.returncode == 0, (seed.stdout, seed.stderr)
    assert (usage_dir / "opencode.json").is_file()
    with contextlib.closing(_db_connect(state_root)) as conn:
        first = conn.execute(
            "SELECT content, sha256, length FROM generation_files"
            " WHERE seq=1 AND kind='pool' AND name='openai.json'"
        ).fetchone()
        second = conn.execute(
            "SELECT content, sha256, length FROM generation_files"
            " WHERE seq=1 AND kind='pool' AND name='opencode.json'"
        ).fetchone()
        assert first is not None and second is not None
        conn.execute(
            "UPDATE generation_files SET content=?, sha256=?, length=?"
            " WHERE seq=1 AND kind='pool' AND name='openai.json'", second)
        conn.execute(
            "UPDATE generation_files SET content=?, sha256=?, length=?"
            " WHERE seq=1 AND kind='pool' AND name='opencode.json'", first)
        conn.commit()
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "digest" in view.stderr.lower(), view.stderr
    assert view.stdout == ""
    _assert_refuses_everywhere(state_root, home,
                               sync_message="digest")


def test_truncated_db_header_refuses_cleanly(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    with open(_db_path(state_root), "r+b") as handle:
        handle.truncate(64)
    _assert_refuses_everywhere(state_root, home,
                               sync_message="not a readable store")


def test_flipped_content_digest_refuses_everywhere(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    with contextlib.closing(_db_connect(state_root)) as conn:
        (digest,) = conn.execute(
            "SELECT content_digest FROM generations WHERE seq=1").fetchone()
        flipped = digest[:-1] + ("0" if digest[-1] != "0" else "1")
        conn.execute("UPDATE generations SET content_digest=? WHERE seq=1",
                     (flipped,))
        conn.commit()
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "digest" in view.stderr.lower(), view.stderr
    assert view.stdout == ""
    _assert_refuses_everywhere(state_root, home,
                               sync_message="digest")


def test_started_after_completed_rejected(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)

    def swap(bundle):
        bundle["started_at"], bundle["completed_at"] = (
            bundle["completed_at"], bundle["started_at"])
        return bundle

    _db_resign(state_root, 1, swap)
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "started_at is after completed_at" in view.stderr
    assert _generation(state_root, home, "--seq", "1").returncode == 2
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)


def test_future_completed_rejected(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 now="2099-06-01T00:00:00Z")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    # The read helpers verify with the real clock, so the committed
    # stamp is asserted from the sync's own generation line instead.
    match = GEN_LINE.search(proc.stdout)
    assert match and match.group(3).startswith("2099-"), proc.stdout

    # Real-clock reads reject the future evidence everywhere (zero
    # skew, per the audit).
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "future" in view.stderr
    assert _generation(state_root, home, "--seq", "1").returncode == 2
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout


def test_future_completed_with_reader_a_second_behind(tmp_path: Path):
    # The spec's explicit pin: a reader 1s behind the writer still
    # refuses (zero skew allowance).
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    read_at = _iso(t0 - timedelta(minutes=30))
    resets = _iso(t0 + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    now_iso = t0.strftime("%Y-%m-%dT%H:%M:%SZ")
    proc = _sync(state_root, home, tmp_path / "nosessions", now=now_iso)
    assert proc.returncode == 0, proc.stderr
    behind = _iso(t0 - timedelta(seconds=1))
    view = _generation(state_root, home, now=behind)
    assert view.returncode == 2, view.stdout
    assert "future" in view.stderr
    listing = _generation(state_root, home, "--list", now=behind)
    assert listing.returncode == 2, listing.stdout


# ── pin 9b: legacy store markers refuse; DB delete resets the stream ────

def test_legacy_manifest_refuses_sync_and_view(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    (usage_dir / "generation.json").write_text("{}", encoding="utf-8")
    for argv in ((), ("--list",), ("--seq", "1")):
        proc = _generation(state_root, home, *argv)
        assert proc.returncode == 2, (argv, proc.stdout)
        assert "legacy generation store present" in proc.stderr, proc.stderr
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "legacy generation store present" in blocked.stderr
    assert not GEN_LINE.search(blocked.stdout), blocked.stdout
    # Nothing was reset: the committed row is untouched.
    assert _latest_seq(state_root) == 1


def test_legacy_dir_refuses_with_and_without_db(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    generations = usage_dir / "generations"
    generations.mkdir()
    (generations / "committed.log").write_text(
        '{"seq": 1}\n', encoding="utf-8")
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "legacy generation store present" in blocked.stderr
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "legacy generation store present" in view.stderr

    # Without generations.db too: legacy markers refuse before the
    # no-committed-generation path.
    state2, home2 = tmp_path / "state2", tmp_path / "home2"
    home2.mkdir()
    usage2 = state2 / "usage"
    (usage2 / "generations").mkdir(parents=True)
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage2, read_at, resets)
    blocked2 = _sync(state2, home2, tmp_path / "nosessions")
    assert blocked2.returncode == 2, (blocked2.stdout, blocked2.stderr)
    assert "legacy generation store present" in blocked2.stderr
    assert not _db_path(state2).exists()
    view2 = _generation(state2, home2)
    assert view2.returncode == 2, view2.stdout
    assert "legacy generation store present" in view2.stderr


def test_db_delete_resets_to_a_new_stream(tmp_path: Path):
    # Deleting generations.db is the explicit reset: the view reports
    # no committed generation (rc 2), and the next sync mints a NEW
    # stream starting at seq 1.
    state_root, home, _usage = _seeded_state(tmp_path)
    first_stream = _stream_id(state_root)
    _db_path(state_root).unlink()

    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "no committed generation" in view.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    assert "no committed generation" in listing.stderr

    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, (nxt.stdout, nxt.stderr)
    match = GEN_LINE.search(nxt.stdout)
    assert match and int(match.group(2)) == 1, nxt.stdout
    assert _stream_id(state_root) != first_stream


# ── pin 9c: --list is a whole read ────────────────────────────────────────

def test_list_reports_no_partial_admit(tmp_path: Path):
    # A fully valid history lists cleanly with gaps always [] (the old
    # orphans wart is gone with the file store); any invalidity refuses
    # the whole read instead of reporting partial rows.
    state_root, home, _usage = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 0, listing.stdout
    doc = json.loads(listing.stdout)
    assert set(doc) == {"stream_id", "generations", "gaps"}
    assert [e["seq"] for e in doc["generations"]] == [1, 2]
    assert doc["gaps"] == []
    assert doc["stream_id"] == _stream_id(state_root)
    # One immutable stream per root: the single stream_id is the
    # store stream, and every row carries it too.
    assert all(row["stream_id"] == _stream_id(state_root)
               for row in doc["generations"])
    for entry in doc["generations"]:
        assert set(entry) == {"seq", "generation_id", "stream_id",
                              "completed_at", "content_digest",
                              "record_digest"}

    _db_exec(state_root, "DELETE FROM generation_files WHERE seq=1")
    _db_exec(state_root, "DELETE FROM generations WHERE seq=1")
    bad = _generation(state_root, home, "--list")
    assert bad.returncode == 2, bad.stdout
    assert bad.stdout == ""


# ── pin 10: volatile display — rows frozen at completed_at ───────────────

def test_generation_reads_identical_across_fake_clocks(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    first = _generation(state_root, home, "--json",
                        now="2031-05-01T00:00:00Z")
    second = _generation(state_root, home, "--json",
                         now="2031-06-01T00:00:00Z")
    assert first.returncode == 0 and second.returncode == 0
    assert first.stdout == second.stdout
    plain_first = _generation(state_root, home, now="2031-05-01T00:00:00Z")
    plain_second = _generation(state_root, home, now="2031-06-01T00:00:00Z")
    assert plain_first.returncode == 0 and plain_second.returncode == 0
    assert plain_first.stdout == plain_second.stdout


# ── pin 11: read-only — tree bytes unchanged; no opencode refresh ────────

def test_generation_reads_are_logically_read_only(tmp_path: Path):
    # Policy 3: readers take plain mode=ro + query_only in ONE read
    # transaction and make NO DB/WAL content change: the DB bytes and
    # any pre-existing -wal bytes are identical after view+list, -shm
    # may appear or change (SQLite-managed bookkeeping), a NEW -wal
    # may appear only at 0 bytes, and no other new files appear. The
    # opencode refresh the show path would perform never happens here.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    timer = tmp_path / "timer.json"
    _write_timer(timer, read_at, resets, percent=42.0)
    seed = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert seed.returncode == 0, seed.stderr
    assert "opencode" in (usage_dir / "opencode.json").read_text(
        encoding="utf-8")
    # A newer timer the sync has not seen yet: show would refresh from
    # it, so the read-only pin is meaningful.
    _write_timer(timer, read_at, resets, percent=99.0)

    before_files = _tree_snapshot(usage_dir)
    before_opencode = (usage_dir / "opencode.json").read_bytes()
    before_mtime = (usage_dir / "opencode.json").stat().st_mtime_ns
    before_db = _db_path(state_root).read_bytes()
    wal_path = usage_dir / "generations.db-wal"
    before_wal = wal_path.read_bytes() if wal_path.exists() else None
    for argv in ((), ("--list",), ("--json",), ("--seq", "1")):
        proc = _generation(state_root, home, *argv)
        assert proc.returncode == 0, (argv, proc.stderr)
    assert _db_path(state_root).read_bytes() == before_db
    if before_wal is None:
        if wal_path.exists():
            assert wal_path.read_bytes() == b"", wal_path.stat()
    else:
        assert wal_path.read_bytes() == before_wal
    after_files = _tree_snapshot(usage_dir)
    new_files = set(after_files) - set(before_files)
    assert new_files <= {"generations.db-wal", "generations.db-shm"}, (
        new_files)
    changed = {name for name in after_files
               if name in before_files
               and after_files[name] != before_files[name]}
    assert changed <= {"generations.db-shm"}, changed
    assert (usage_dir / "opencode.json").read_bytes() == before_opencode
    assert (usage_dir / "opencode.json").stat().st_mtime_ns == before_mtime

    # The setup really is one where show would refresh opencode ...
    show = _show(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert show.returncode == 0, show.stderr
    assert (usage_dir / "opencode.json").read_bytes() != before_opencode


# ── pin 12: concurrent syncs+reads — always one whole generation ─────────

def test_concurrent_syncs_and_reads_always_whole(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    first = _sync(state_root, home, tmp_path / "nosessions")
    assert first.returncode == 0, first.stderr

    server, _thread, _puts, url = _start_gateway("ok")
    errors: list = []
    stop = threading.Event()

    def churn() -> None:
        try:
            for _ in range(4):
                proc = _sync(state_root, home, tmp_path / "nosessions",
                             gateway=url, token=True)
                if proc.returncode != 0:
                    errors.append(("sync", proc.returncode, proc.stderr))
                    return
        finally:
            stop.set()

    worker = threading.Thread(target=churn, daemon=True)
    worker.start()
    try:
        for _ in range(12):
            view = _generation(state_root, home, "--json")
            if view.returncode != 0:
                errors.append(("generation", view.returncode, view.stderr))
                break
            doc = json.loads(view.stdout)
            bundle = _read_bundle(state_root, doc["generation"]["seq"])
            # The view must be one whole generation: the bundle it names
            # is self-consistent and its digest verifies. The store may
            # already have moved past it; it must never regress behind
            # it.
            if bundle["generation_id"] != doc["generation"]["generation_id"]:
                errors.append(("mismatch", doc["generation"]))
                break
            if _latest_seq(state_root) < doc["generation"]["seq"]:
                errors.append(("regressed", doc["generation"]))
                break
            if _hand_digest(bundle) != doc["generation"]["digest"]:
                errors.append(("digest", doc["generation"]))
                break
            show = _show(state_root, home, tmp_path / "nosessions", "--json")
            if show.returncode != 0:
                errors.append(("show", show.returncode, show.stderr))
                break
    finally:
        worker.join(timeout=300)
        _stop_gateway(server)
    assert not errors, errors[:1]
    assert stop.is_set()
    # Every committed row is valid and chained after the churn.
    assert _latest_seq(state_root) == 5
    previous = None
    for seq in range(1, 6):
        bundle = _read_bundle(state_root, seq)
        assert _hand_digest(bundle) == bundle["content_digest"]
        assert bundle["prev_record_digest"] == previous
        previous = bundle["record_digest"]


# ── pin 14: missing pool file recorded absent ────────────────────────────

def test_missing_pool_file_recorded_absent(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    bundle = _read_bundle(state_root, 1)
    assert bundle["files"]["claude.json"] == {"kind": "pool",
                                             "state": "absent"}
    assert bundle["files"]["openai.json"]["sha256"]

    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    rows = {row["pool"]: row for row in json.loads(view.stdout)["rows"]}
    claude = rows["Claude"]
    assert claude["window"] is None and claude["status"] == "missing"
    assert claude["used_pct"] is None


# ── pin F5: strict evidence, microsecond precision, fallback inputs ────

def _write_claude_dupkey(usage_dir: Path, read_at: str, resets: str) -> None:
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "claude.json").write_text(
        '{"provider": "x", "read_at": "' + read_at + '", '
        '"windows": {"day": {"used_percentage": 11.0, '
        '"resets_at": "' + resets + '"}}, '
        '"windows": {"day": {"used_percentage": 99.0, '
        '"resets_at": "' + resets + '"}}}"',
        encoding="utf-8")


def _view_rows(state_root: Path, home: Path) -> dict:
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    return {row["pool"]: row
            for row in json.loads(view.stdout)["rows"]}


def test_duplicate_key_pool_file_is_invalid_evidence(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    _write_claude_dupkey(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    bundle = _read_bundle(state_root, 1)
    record = bundle["files"]["claude.json"]
    assert record["state"] == "invalid" and "duplicate key" in record["invalid"]
    assert record["sha256"] and record["content_b64"]
    rows = _view_rows(state_root, home)
    assert rows["Claude"]["window"] is None
    assert rows["Claude"]["status"] == "missing"
    assert not [r for r in json.loads(_generation(
        state_root, home, "--json").stdout)["rows"]
        if r["pool"] == "Claude" and r["status"] == "ok"]


def test_nan_pool_file_is_invalid_evidence(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "openai.json").write_text(
        '{"provider": "openai", "source": "test", '
        f'"read_at": "{read_at}", "windows": {{"week": '
        f'{{"used_percentage": NaN, "resets_at": "{resets}"}}}}}}',
        encoding="utf-8")
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    bundle = _read_bundle(state_root, 1)
    assert "NaN" in bundle["files"]["openai.json"].get("invalid", "")
    rows = _view_rows(state_root, home)
    assert rows["OpenAI"]["status"] == "missing"
    assert rows["OpenAI"]["used_pct"] is None


def test_nonfinite_float_pool_file_is_invalid_and_never_ok(tmp_path: Path):
    # Finding 6: 1e400 parses to Infinity and is invalid evidence —
    # never an ok row, never "Infinity" in the view JSON.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "openai.json").write_text(
        '{"provider": "openai", "source": "test", '
        f'"read_at": "{read_at}", "windows": {{"week": '
        f'{{"used_percentage": 1e400, "resets_at": "{resets}"}}}}}}',
        encoding="utf-8")
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    bundle = _read_bundle(state_root, 1)
    record = bundle["files"]["openai.json"]
    assert record["state"] == "invalid"
    assert "non-finite" in record["invalid"]
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    assert "Infinity" not in view.stdout
    rows = {row["pool"]: row for row in json.loads(view.stdout)["rows"]}
    assert rows["OpenAI"]["status"] == "missing"
    assert rows["OpenAI"]["used_pct"] is None


def test_huge_int_pool_file_never_crashes_nor_infinity(tmp_path: Path):
    # Finding 6 wholesale: an int whose float() overflows parses exactly
    # at staging, so the derivation — not the parse — must neutralize
    # it: the window is skipped, the pool reads absent, nothing crashes
    # and no Infinity reaches the view JSON. (The staged record stays
    # present: it carries no non-finite value itself.)
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "openai.json").write_text(
        '{"provider": "openai", "source": "test", '
        f'"read_at": "{read_at}", "windows": {{"week": '
        f'{{"used_percentage": {"1" * 400}, "resets_at": "{resets}"}}}}}}',
        encoding="utf-8")
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    bundle = _read_bundle(state_root, 1)
    assert bundle["files"]["openai.json"]["state"] == "present"
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    assert "Infinity" not in view.stdout
    rows = {row["pool"]: row for row in json.loads(view.stdout)["rows"]}
    assert rows["OpenAI"]["status"] == "missing"
    assert rows["OpenAI"]["used_pct"] is None


def test_junk_appended_pool_file_is_invalid_evidence(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    with open(usage_dir / "openai.json", "a", encoding="utf-8") as handle:
        handle.write("\nNOT JSON{{{")
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert _read_bundle(state_root, 1)["files"]["openai.json"]["state"] == (
        "invalid")
    rows = _view_rows(state_root, home)
    assert rows["OpenAI"]["status"] == "missing"


def test_microsecond_stamps_round_trip_verbatim(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    base = datetime.now(timezone.utc).replace(microsecond=0)
    read_at = base.strftime("%Y-%m-%dT%H:%M:%S") + ".123456Z"
    resets = (base + timedelta(days=30)).strftime(
        "%Y-%m-%dT%H:%M:%S") + ".123456Z"
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    rows = [r for r in json.loads(view.stdout)["rows"]
            if r.get("pool") == "OpenAI" and r["status"] == "ok"]
    assert rows, view.stdout
    assert all(r["read_at"] == read_at for r in rows), rows
    assert all(r["resets_at"] == resets for r in rows), rows


def test_provider_fallback_file_is_a_generation_input(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "alt.json").write_text(json.dumps({
        "provider": "openai", "source": "test", "read_at": read_at,
        "windows": {"week": {"used_percentage": 33.0,
                             "resets_at": resets}}}), encoding="utf-8")
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    bundle = _read_bundle(state_root, 1)
    assert bundle["files"]["alt.json"]["state"] == "present"
    assert bundle["files"]["alt.json"]["sha256"]
    assert bundle["files"]["openai.json"] == {"kind": "pool",
                                             "state": "absent"}
    rows = _view_rows(state_root, home)
    assert rows["OpenAI"]["status"] == "ok"
    assert rows["OpenAI"]["used_pct"] == 33.0
    assert rows["OpenAI"]["source"] == "test"


def test_unreadable_pool_file_surfaced_and_recorded(tmp_path: Path):
    # Finding 6: a listed pool file that cannot be read is surfaced
    # (loud stderr) and recorded (state=unreadable), never silently
    # skipped — and the pool reads absent in the view.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    target = _write_openai(usage_dir, read_at, resets)
    target.chmod(0o000)
    if os.access(target, os.R_OK):  # pragma: no cover - root schedulers
        pytest.skip("unreadable fixtures need a non-root reader")
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "cannot read openai.json" in proc.stderr, proc.stderr
    record = _read_bundle(state_root, 1)["files"]["openai.json"]
    assert record["state"] == "unreadable"
    assert "cannot read openai.json" in record["unreadable"]
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    facts = json.loads(view.stdout)["generation"]["files"]
    assert facts["openai.json"]["state"] == "unreadable"
    rows = {row["pool"]: row for row in json.loads(view.stdout)["rows"]}
    assert rows["OpenAI"]["status"] == "missing"


# ── pin 15: no state at all ──────────────────────────────────────────────

def test_no_state_then_first_sync_is_seq_1(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()

    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "no committed generation" in view.stderr

    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, proc.stderr
    match = GEN_LINE.search(proc.stdout)
    assert match and int(match.group(2)) == 1
    assert _latest_seq(state_root) == 1


# ── pin F1: failed local writes => rc 1, no generation, prior readable ──

def _write_fail_muse(path_prefix: Path) -> None:
    """A `muse` binary that fails: command-failed acquisition."""
    path_prefix.mkdir(parents=True, exist_ok=True)
    muse_bin = path_prefix / "muse"
    muse_bin.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    muse_bin.chmod(0o755)


def _write_idle_muse(path_prefix: Path) -> None:
    """A `muse` binary reporting an idle subscription (missing evidence)."""
    path_prefix.mkdir(parents=True, exist_ok=True)
    muse_bin = path_prefix / "muse"
    body = json.dumps({"schemaVersion": 1, "allowance": None,
                       "reason": "all quiet"})
    muse_bin.write_text(f"#!/bin/sh\nprintf '%s' '{body}'\n",
                        encoding="utf-8")
    muse_bin.chmod(0o755)


def test_openai_write_failure_returns_1_and_keeps_prior(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    sessions = tmp_path / "sessions"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    resets_epoch = int((datetime.now(timezone.utc)
                        + timedelta(days=30)).timestamp())
    _write_rollout(sessions, read_at, resets_epoch)
    seed = _sync(state_root, home, sessions)
    assert seed.returncode == 0, seed.stderr
    assert _latest_seq(state_root) == 1

    # Evidence exists, so the writer attempts the write and fails: the
    # openai.json target is a directory.
    (usage_dir / "openai.json").unlink()
    (usage_dir / "openai.json").mkdir()
    proc = _sync(state_root, home, sessions)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "refresh failed" in proc.stderr
    assert "Traceback" not in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1
    assert _generation_count(state_root) == 1
    view = _generation(state_root, home)
    assert view.returncode == 0, view.stderr


def test_opencode_write_failure_returns_1_and_keeps_prior(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    timer = _write_timer(tmp_path / "timer.json", read_at, resets)
    seed = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert seed.returncode == 0, seed.stderr
    assert _latest_seq(state_root) == 1

    (usage_dir / "opencode.json").unlink()
    (usage_dir / "opencode.json").mkdir()
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "refresh failed" in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1
    view = _generation(state_root, home)
    assert view.returncode == 0, view.stderr


def test_muse_failure_returns_1_and_keeps_prior(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    bindir = tmp_path / "bin"
    _write_fail_muse(bindir)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 path_prefix=str(bindir))
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "Muse command failed" in proc.stdout
    assert "refresh failed" in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1
    assert json.loads(_generation(
        state_root, home, "--json").stdout)["generation"]["seq"] == 1


def test_muse_idle_is_missing_evidence_not_failure(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    bindir = tmp_path / "bin"
    _write_idle_muse(bindir)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 path_prefix=str(bindir))
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "Muse idle" in proc.stdout
    assert _latest_seq(state_root) == 2


# ── pin: half-configured push => PUSH_FAILED rc 1, no generation ──────────

def test_gateway_without_token_fails_push(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    _server, _thread, puts, url = _start_gateway("ok")
    try:
        proc = _sync(state_root, home, tmp_path / "nosessions",
                     gateway=url)
    finally:
        _stop_gateway(_server)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "roster push failed" in proc.stderr
    assert "no token resolves" in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1
    assert puts == []


def test_token_without_gateway_fails_push(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    proc = _sync(state_root, home, tmp_path / "nosessions", token=True)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "roster push failed" in proc.stderr
    assert "no gateway" in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1


def test_unreadable_token_file_fails_push(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    token_file = tmp_path / "token"
    token_file.mkdir()  # a directory is not a readable token file
    _server, _thread, _puts, url = _start_gateway("ok")
    try:
        proc = _sync(state_root, home, tmp_path / "nosessions",
                     gateway=url, token_file=token_file)
    finally:
        _stop_gateway(_server)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "roster push failed" in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1


def test_explicit_missing_token_file_fails_push_without_gateway(
        tmp_path: Path):
    # Finding 5: an explicitly named --token-file that cannot be read is
    # configured-but-unavailable EVEN with no gateway (wholly
    # unconfigured without the explicit flag still fails open).
    state_root, home, _usage = _seeded_state(tmp_path)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 token_file=tmp_path / "no-such-token")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "roster push failed" in proc.stderr
    assert "named token file" in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1


def test_explicit_unreadable_token_file_fails_push_without_gateway(
        tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)
    token_file = tmp_path / "token"
    token_file.mkdir()  # a directory is not a readable token file
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 token_file=token_file)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "roster push failed" in proc.stderr
    assert "named token file" in proc.stderr
    assert not GEN_LINE.search(proc.stdout), proc.stdout
    assert _latest_seq(state_root) == 1
    # The --json null tuple still reports the failure exactly once.
    as_json = _sync(state_root, home, tmp_path / "nosessions",
                    token_file=token_file, as_json=True)
    assert as_json.returncode == 1, (as_json.stdout, as_json.stderr)
    assert json.loads(as_json.stdout.strip().splitlines()[-1]) == {
        "generation_id": None, "reason": "roster push failed"}


# ── pin: finding 5 — exactly one generation outcome per sync ─────────────

def _run_sync_in_process(tmp_path: Path, monkeypatch, *extra):
    """Direct _run_sync with the network/clock-free unit harness."""
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(tmp_path / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root), *extra])
    return _run_sync(args), state_root, home


def test_lock_release_failure_still_single_success_tuple(
        tmp_path, monkeypatch, capsys):
    # Finding 5: the commit already returned, so the outcome is SUCCESS
    # — a fault-injected lock-release error is a stderr warning only:
    # exactly one tuple on stdout, rc 0, and the generation reads back.
    rc, state_root, home = _run_sync_in_process(tmp_path, monkeypatch,
                                                "--json")
    assert rc == 0, capsys.readouterr()
    first_out = capsys.readouterr()
    assert len(GEN_LINE.findall(first_out.out)) == 1, first_out.out

    def fail_release(_handle):
        raise OSError("injected lock release failure")

    monkeypatch.setattr(gen, "_flock_release", fail_release)
    rc, _state, _home = _run_sync_in_process(tmp_path, monkeypatch,
                                             "--json")
    captured = capsys.readouterr()
    assert rc == 0, (captured.out, captured.err)
    assert len(GEN_LINE.findall(captured.out)) == 1, captured.out
    tuples = [json.loads(line) for line in captured.out.splitlines()
              if line.startswith("{")]
    assert len(tuples) == 1 and tuples[0]["seq"] == 2, captured.out
    assert tuples[0]["generation_id"].endswith(":2")
    assert "null" not in captured.out
    assert "warning" in captured.err.lower(), captured.err
    view = _generation(state_root, home, "--seq", "2", "--json")
    assert view.returncode == 0, view.stderr
    assert json.loads(view.stdout)["generation"]["seq"] == 2


def test_sync_maps_commit_errors_to_rc(tmp_path, monkeypatch, capsys):
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    parser = _build_parser()

    def run(extra=()):
        args = parser.parse_args(
            ["sync", "--codex-sessions", str(tmp_path / "nosessions"),
             "--as", "testcell", "--state-root", str(state_root),
             *extra])
        return _run_sync(args)

    def fail_commit(exc):
        def raiser(*args, **kwargs):
            raise exc
        return raiser

    # The INDETERMINATE outcome is gone with the file store: post-commit
    # failures are warnings now, so commit only maps to rc 1 / rc 2.
    monkeypatch.setattr(gen, "commit",
                        fail_commit(gen.CommitFailedError("injected")))
    assert run(("--json",)) == 1
    assert '"reason": "commit failed"' in capsys.readouterr().out

    monkeypatch.setattr(gen, "commit",
                        fail_commit(gen.CorruptStateError("injected")))
    assert run() == 2


def test_sync_loads_pool_map_once(tmp_path, monkeypatch, capsys):
    # The push plan and the bundle bind ONE staged input set: the map is
    # not reloaded after the network phase.
    import swarph_cli.commands.usage as usage_cmd
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    real_load = usage_cmd.load_pool_map
    calls: list = []

    def counting(usage_dir_arg=None):
        calls.append(usage_dir_arg)
        return real_load(usage_dir_arg)

    monkeypatch.setattr(usage_cmd, "load_pool_map", counting)
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(tmp_path / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root)])
    assert _run_sync(args) == 0
    assert len(calls) == 1, calls


# ── pin: durability order + fault injection (SQLite terms) ──────────────

def _fresh_staged(usage_dir):
    """Fresh staged inputs over an empty usage dir (unit-level)."""
    from swarph_cli.usage import load_pool_map
    pool_map = load_pool_map(None)
    return pool_map, gen.stage_inputs(usage_dir, pool_map)


def test_commit_applies_sqlite_durability_profile(tmp_path, monkeypatch):
    # The writer profile: WAL, FULL synchronous, foreign keys, one
    # transaction per generation — pinned on the committed store.
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    pool_map, staged = _fresh_staged(usage_dir)
    entry = gen.commit(usage_dir, pool_map, gen.now(), staged)
    assert entry["seq"] == 1
    # Pragma reads (no writes): a plain connection reports the stored
    # profile. Readers take plain mode=ro (never immutable=1 on this
    # mutable WAL store), so the profile pin cannot use a reader: a
    # read-only open reports its own journal mode, not the stored one.
    # foreign_keys is per-connection rather than stored, so it is
    # pinned behaviorally below instead of by pragma readback.
    with contextlib.closing(_db_connect(tmp_path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == (
            "wal")
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    with contextlib.closing(_db_connect(tmp_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            conn.execute(
                "INSERT INTO generation_files(seq, name, kind, state)"
                " VALUES (99999, 'nope.json', 'pool', 'absent')")
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover - FK enforcement must fire
            raise AssertionError("expected an FK IntegrityError")
        conn.rollback()


def test_writer_connection_executes_durability_pragmas(tmp_path, monkeypatch):
    # synchronous is per-connection and NOT stored, so a readback on a
    # fresh connection cannot pin it (it reports that connection's own
    # default). Trace the WRITER connection's statements instead: the
    # durability profile must be executed, in WAL with FULL sync, and
    # the write must begin IMMEDIATE.
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    pool_map, staged = _fresh_staged(usage_dir)
    statements = []
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(gen.sqlite3, "connect", traced)
    entry = gen.commit(usage_dir, pool_map, gen.now(), staged)
    assert entry["seq"] == 1
    executed = "\n".join(statements).upper()
    assert "PRAGMA JOURNAL_MODE=WAL" in executed, executed
    assert "PRAGMA SYNCHRONOUS=FULL" in executed, executed
    assert "BEGIN IMMEDIATE" in executed, executed


def test_view_succeeds_on_readonly_db_file(tmp_path: Path):
    # The reader must be opened read-only in fact, not just by intent:
    # with the DB file chmod 444 (post-checkpoint, no live -wal), a
    # read-write open fails at the OS while mode=ro serves rows.
    import os as _os
    if _os.geteuid() == 0:
        pytest.skip("root ignores file modes")
    state_root, home, usage_dir = _seeded_state(tmp_path)
    db_path = _db_path(state_root)
    _os.chmod(db_path, 0o444)
    try:
        view = _generation(state_root, home, "--json")
        assert view.returncode == 0, view.stderr
        assert json.loads(view.stdout)["generation"]["seq"] == 1
    finally:
        _os.chmod(db_path, 0o644)


def test_reader_opens_mode_ro_uri(tmp_path: Path, monkeypatch):
    # The bar names the mechanism itself: readers open mode=ro (never
    # rwc, never immutable=1 on this mutable WAL store). A well-behaved
    # rwc reader writes nothing either, so only the open URI
    # distinguishes them — pin it at the connect call.
    state_root, home, usage_dir = _seeded_state(tmp_path)
    uris = []
    real_connect = sqlite3.connect

    def recording(*args, **kwargs):
        uris.append(args[0] if args else kwargs.get("database", ""))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(gen.sqlite3, "connect", recording)
    _entry, _bundle = gen.load_committed(usage_dir)
    assert uris, "reader never connected"
    assert all("mode=ro" in u for u in uris), uris
    assert not any("mode=rwc" in u for u in uris), uris
    assert not any("immutable" in u for u in uris), uris


def test_commit_fsyncs_usage_dir_and_parent_on_creation(
        tmp_path, monkeypatch):
    # v8 Fix 3 ordering on a fresh root, traced through the real
    # commit: the WHOLE ancestor chain innermost-first — fsync(usage_dir),
    # fsync(state_root), then every ancestor to the filesystem root —
    # BEFORE the generation INSERT (usage_dir is fsynced again after
    # DB creation/DDL for the db/-wal/-shm entries). Removing any
    # barrier (the mutant) fails this pin.
    usage_dir = tmp_path / "newroot" / "usage"
    state_root = tmp_path / "newroot"
    pool_map, staged = _fresh_staged(usage_dir)
    calls: list = []
    real_fsync_dir = gen._fsync_dir
    real_insert = gen._insert_generation_row

    def spy_fsync(path):
        calls.append(str(path))
        return real_fsync_dir(path)

    def spy_insert(conn, **kwargs):
        calls.append("INSERT generation")
        return real_insert(conn, **kwargs)

    monkeypatch.setattr(gen, "_fsync_dir", spy_fsync)
    monkeypatch.setattr(gen, "_insert_generation_row", spy_insert)
    entry = gen.commit(usage_dir, pool_map, gen.now(), staged)
    assert entry["seq"] == 1
    assert calls.index(str(usage_dir)) < calls.index(
        "INSERT generation"), calls
    assert calls.index(str(state_root)) < calls.index(
        "INSERT generation"), calls
    assert calls.index(str(state_root.parent)) < calls.index(
        "INSERT generation"), calls
    assert calls.index(str(usage_dir)) < calls.index(
        str(state_root)) < calls.index(str(state_root.parent)), calls
    # The chain walks past the state root to the filesystem root.
    assert str(tmp_path) in calls, calls


def test_fsync_dir_really_fsyncs(tmp_path, monkeypatch):
    # The wrapper itself performs the syscall (gutting _fsync_dir's body
    # — the remove-the-dir-fsyncs mutant in its other form — fails here).
    import os as _os
    seen = []
    real_fsync = _os.fsync
    monkeypatch.setattr(_os, "fsync",
                        lambda fd: (seen.append(fd), real_fsync(fd))[1])
    gen._fsync_dir(tmp_path)
    assert len(seen) == 1


def test_mid_transaction_fault_rolls_back_and_next_seq_follows(
        tmp_path, monkeypatch):
    # Crash atomicity, unit-level: a fault after the generation INSERT
    # but before COMMIT leaves the prior generation intact and readable
    # (rollback), and the next commit takes the very next seq with no
    # wedge — the transaction burned nothing.
    state_root, home, usage_dir = _seeded_state(tmp_path)
    from swarph_cli.usage import load_pool_map
    pool_map = load_pool_map(None)
    staged = gen.stage_inputs(usage_dir, pool_map)

    real_insert_files = gen._insert_file_rows

    def fail_mid_transaction(_conn, _seq, _params):
        raise OSError("injected fault between generation row and COMMIT")

    gen._insert_file_rows = fail_mid_transaction
    try:
        gen.commit(usage_dir, pool_map, gen.now(), staged)
    except gen.CommitFailedError:
        pass
    else:  # pragma: no cover - the fault must raise
        raise AssertionError("expected CommitFailedError")
    finally:
        gen._insert_file_rows = real_insert_files
    assert _latest_seq(state_root) == 1
    _entry, bundle = gen.load_committed(usage_dir)
    assert bundle["seq"] == 1
    assert gen.check_syncable(usage_dir)["latest_seq"] == 1

    restaged = gen.stage_inputs(usage_dir, pool_map)
    entry = gen.commit(usage_dir, pool_map, gen.now(), restaged)
    assert entry["seq"] == 2
    assert entry["generation_id"].endswith(":2")
    assert gen.check_syncable(usage_dir)["latest_seq"] == 2
    # No subprocess SIGKILL pin: manufacturing a kill point inside the
    # single sqlite transaction is not cheap, and the fault-injection
    # pin above plus WAL semantics cover the same atomicity property.


def test_post_commit_checkpoint_failure_warns_and_stays_success(
        tmp_path, monkeypatch, capsys):
    # Finding 5: the checkpoint runs AFTER the durable COMMIT, so its
    # failure is a stderr warning — the entry still returns.
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    pool_map, staged = _fresh_staged(usage_dir)

    def fail_checkpoint(_conn):
        raise sqlite3.OperationalError("injected checkpoint failure")

    monkeypatch.setattr(gen, "_checkpoint_wal", fail_checkpoint)
    entry = gen.commit(usage_dir, pool_map, gen.now(), staged)
    assert entry["seq"] == 1
    assert "post-commit wal checkpoint failed" in capsys.readouterr().err
    _entry, bundle = gen.load_committed(usage_dir)
    assert bundle["seq"] == 1


def test_post_commit_usage_fsync_failure_warns_and_stays_success(
        tmp_path, monkeypatch, capsys):
    # Finding 5: the usage-dir fsync AFTER the durable COMMIT (both
    # pre-commit usage-dir fsyncs on a new DB — the chain barrier and
    # the post-schema barrier — are a hard rc 1 instead) stays a
    # stderr warning — the entry still returns.
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    pool_map, staged = _fresh_staged(usage_dir)
    real_fsync_dir = gen._fsync_dir
    calls: list = []

    def fail_third_usage_fsync(path):
        calls.append(str(path))
        if str(path) == str(usage_dir) and calls.count(
                str(usage_dir)) > 2:
            raise OSError("injected post-commit usage-dir fsync failure")
        return real_fsync_dir(path)

    monkeypatch.setattr(gen, "_fsync_dir", fail_third_usage_fsync)
    entry = gen.commit(usage_dir, pool_map, gen.now(), staged)
    assert entry["seq"] == 1
    assert "post-commit usage-dir fsync failed" in capsys.readouterr().err
    _entry, bundle = gen.load_committed(usage_dir)
    assert bundle["seq"] == 1


def test_writer_clock_regression_refuses_commit(tmp_path):
    # The writer's own clock check (unit-level: the CLI gate's zero-skew
    # future check fires first with any single clock).
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    pool_map, staged = _fresh_staged(usage_dir)
    from datetime import timezone as _tz
    future_start = datetime.now(_tz.utc) + timedelta(hours=1)
    try:
        gen.commit(usage_dir, pool_map, future_start, staged)
    except gen.ClockRegressionError as exc:
        assert "clock regression" in str(exc)
    else:  # pragma: no cover - the clock check must fire
        raise AssertionError("expected ClockRegressionError")


# ── pin: lock-as-directory, row-shape validators, canonical roots ───────

def test_lock_directory_fails_sync_clean_and_show_readonly(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    timer = _write_timer(tmp_path / "timer.json", read_at, resets)
    seed = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert seed.returncode == 0, seed.stderr
    # A newer timer the show path would refresh from if it wrote.
    _write_timer(tmp_path / "timer.json", read_at, resets, percent=99.0)
    (usage_dir / ".sync.lock").unlink()
    (usage_dir / ".sync.lock").mkdir()
    before = _tree_snapshot(usage_dir)

    sync = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer, as_json=True)
    assert sync.returncode == 1, (sync.stdout, sync.stderr)
    assert "cannot lock" in sync.stderr
    assert "Traceback" not in sync.stderr
    assert json.loads(sync.stdout.strip().splitlines()[-1]) == {
        "generation_id": None, "reason": "lock failed"}
    # NOTE: no _latest_seq readback here: even a plain mode=ro open
    # creates -shm/-wal bookkeeping files, which would dirty the
    # byte-identical tree pin below. rc 1 with no generation line
    # already proves nothing committed.

    show = _show(state_root, home, tmp_path / "nosessions", "--json",
                 opencode_file=timer)
    assert show.returncode == 0, show.stderr
    assert json.loads(show.stdout)["rows"]
    # No writes at all: the tree is byte-identical (no snapshot file
    # created, no opencode refresh from the newer timer).
    assert _tree_snapshot(usage_dir) == before


def test_record_shapes_reject_unknown_and_mixed_fields():
    # F4, DB terms: the file-store envelopes are gone (SQLite CHECKs own
    # them now), but the staged-record validator still rejects unknown
    # AND missing fields at every level, never mixing states.
    with pytest.raises(gen.GenerationError, match="unknown fields"):
        gen.validate_file_record(
            "openai.json",
            {"kind": "pool", "state": "present",
             "sha256": "0" * 64, "length": 3, "content_b64": "e30=",
             "zzz": 1})
    with pytest.raises(gen.GenerationError, match="missing fields"):
        gen.validate_file_record("openai.json", {"kind": "pool",
                                                 "state": "present"})
    with pytest.raises(gen.GenerationError, match="no valid state"):
        gen.validate_file_record("openai.json", {"kind": "pool",
                                                 "state": "bogus"})
    with pytest.raises(gen.GenerationError, match="unknown fields"):
        gen.validate_file_record(
            "xai-key-map.json",
            {"kind": "input", "state": "absent", "zzz": True})
    # The valid shapes admit.
    gen.validate_file_record(
        "openai.json",
        {"kind": "pool", "state": "present",
         "sha256": hashlib.sha256(b"{}").hexdigest(), "length": 2,
         "content_b64": "e30="})
    gen.validate_file_record("claude.json", {"kind": "pool",
                                             "state": "absent"})
    gen.validate_file_record(
        "xai-key-map.json",
        {"kind": "input", "state": "unreadable",
         "unreadable": "cannot read xai-key-map.json: denied"})


def test_relative_state_root_resolves_absolute(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    usage_dir = tmp_path / "state" / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(Path("state"), home, tmp_path / "nosessions", as_json=True,
                 cwd=tmp_path)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    doc = json.loads(proc.stdout.strip().splitlines()[-1])
    assert doc["state_root"] == str((tmp_path / "state").resolve())
    assert doc["usage_dir"] == str((tmp_path / "state" / "usage").resolve())


# ── pin: view JSON carries per-file validity facts ───────────────────────

def test_view_json_carries_files_and_digest_facts(tmp_path: Path):
    # Finding 6: validity/absence is visible WITHOUT reading code —
    # every emitted generation document names each pool file's state,
    # sha256 and reason, plus the pool_map and content digests.
    state_root, home, _usage = _seeded_state(tmp_path)
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    doc = json.loads(view.stdout)
    info = doc["generation"]
    bundle = _read_bundle(state_root, 1)
    assert info["pool_map_digest"] == bundle["pool_map_digest"]
    assert info["content_digest"] == bundle["content_digest"]
    facts = info["files"]
    assert set(facts) == (set(bundle["files"])
                          | {f"inputs/{name}"
                             for name in bundle["inputs"]})
    for name, fact in facts.items():
        assert set(fact) == {"state", "sha256", "invalid_reason"}, name
    assert facts["openai.json"]["state"] == "present"
    assert facts["openai.json"]["sha256"] == (
        bundle["files"]["openai.json"]["sha256"])
    assert facts["openai.json"]["invalid_reason"] is None
    assert facts["claude.json"] == {"state": "absent", "sha256": None,
                                   "invalid_reason": None}
    assert facts["inputs/xai-key-map.json"]["state"] == "absent"


# ── pin: finding 7 — xAI key-map four-state show/view parity ─────────────

_KEY_UUIDS = ("11111111-1111-1111-1111-111111111111",
              "22222222-2222-2222-2222-222222222222")


def _write_xai(usage_dir: Path, read_at: str) -> None:
    moment = datetime.fromisoformat(read_at.replace("Z", "+00:00"))
    cutoff = moment.replace(microsecond=0)
    month = cutoff.replace(hour=0, minute=0, second=0,
                           microsecond=0).replace(day=1)
    next_month = (month + timedelta(days=32)).replace(day=1)
    resets = _iso(next_month)
    (usage_dir / "xai.json").write_text(json.dumps({
        "provider": "xai-api", "source": "xai management api",
        "read_at": read_at,
        "balance": {"remaining_usd": 10.0},
        "windows": {
            "day": {"spend_usd": 5.0},
            "month": {"spend_usd": 20.0, "resets_at": resets},
        },
        "by_key": {
            _KEY_UUIDS[0]: {"day_usd": 2.0, "month_usd": 8.0},
            _KEY_UUIDS[1]: {"day_usd": 1.0, "month_usd": 4.0},
        },
    }), encoding="utf-8")


def _write_key_map(usage_dir: Path, payload, *, unreadable: bool = False,
                   mode: int = 0o600) -> Path:
    path = usage_dir / "xai-key-map.json"
    if payload is not None:
        path.write_text(payload, encoding="utf-8")
        path.chmod(mode)  # the private reader requires exactly 0600
    if unreadable:
        path.chmod(0o000)
        if os.access(path, os.R_OK):  # pragma: no cover - root schedulers
            pytest.skip("unreadable fixtures need a non-root reader")
    return path


def _xai_rows(state_root: Path, home: Path, sessions: Path,
              opencode_file) -> tuple:
    show = _show(state_root, home, sessions, "--json",
                 opencode_file=opencode_file)
    assert show.returncode == 0, show.stderr
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    show_xai = [r for r in json.loads(show.stdout)["rows"]
                if r["pool"] == "xAI API"]
    view_xai = [r for r in json.loads(view.stdout)["rows"]
                if r["pool"] == "xAI API"]
    assert show_xai and view_xai
    return show_xai, view_xai


_CLOCK_FLOAT_KEYS = ("age_h", "resets_in_h")


def _rows_without_clock(rows: list) -> list:
    """Row dicts minus the wall-clock-derived floats.

    Show derives rows at WALL time while the generation view derives
    them at completed_at, so age_h/resets_in_h legitimately differ
    across a (rounding) second boundary. Show has no SWARPH_USAGE_NOW
    clock hook (it calls datetime.now directly), so the freeze-both
    route is unavailable: parity comparisons exclude exactly these
    two floats while keeping raw read_at/resets_at strings, status,
    used_pct and attribution compared exactly.
    """
    return [{key: value for key, value in row.items()
             if key not in _CLOCK_FLOAT_KEYS}
            for row in rows]


def test_xai_key_map_four_state_show_view_parity(tmp_path: Path):
    # Finding A: the staged key-map input keeps SIX states, and show
    # (disk) agrees with the generation view (staged) exactly in all of
    # them — attribution unavailable in both for invalid, unreadable,
    # oversize and wrong-mode, and never-absent for the last three.
    # Staging calls the SAME bounded private reader the disk path uses.
    from swarph_cli.usage import load_pool_map
    from swarph_cli.usage import xai as _xai
    cells = next(p["cells"] for p in load_pool_map(None)["pools"]
                 if p["pool"] == "xAI API")
    assert "gridiron" in cells

    valid_payload = json.dumps({_KEY_UUIDS[0]: "gridiron"})
    oversize_payload = (json.dumps({_KEY_UUIDS[0]: "gridiron"})
                        + " " * (_xai._MAX_BODY + 100))
    cases = {
        "valid": (valid_payload, {}),
        "absent": (None, {}),
        "invalid": ("{not json", {}),
        "unreadable": (valid_payload, {"unreadable": True}),
        "oversize": (oversize_payload, {}),
        "wrong-mode": (valid_payload, {"mode": 0o644}),
    }
    for name, (payload, options) in cases.items():
        state_root, home = tmp_path / name / "state", tmp_path / name / "home"
        home.mkdir(parents=True)
        usage_dir = state_root / "usage"
        read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _write_openai(usage_dir, read_at, resets)
        _write_xai(usage_dir, read_at)
        if name == "absent":
            assert not (usage_dir / "xai-key-map.json").exists()
        else:
            _write_key_map(usage_dir, payload, **options)
        timer = _write_timer(tmp_path / name / "timer.json", read_at,
                             resets)
        proc = _sync(state_root, home, tmp_path / "nosessions",
                     opencode_file=timer)
        assert proc.returncode == 0, (name, proc.stdout, proc.stderr)

        bundle = _read_bundle(state_root, 1)
        key_record = bundle["inputs"]["xai-key-map.json"]
        # Oversize binds empty content with an explicit reason: the
        # record is invalid — attribution unavailable, never the absent
        # baseline — exactly like show classifies it.
        expected_state = {"valid": "present", "absent": "absent",
                          "invalid": "invalid",
                          "unreadable": "unreadable",
                          "oversize": "invalid",
                          "wrong-mode": "unreadable"}[name]
        assert key_record["state"] == expected_state, name

        show_xai, view_xai = _xai_rows(state_root, home,
                                      tmp_path / "nosessions", timer)
        # Clock-parity exclusion route (see _rows_without_clock):
        # the attribution assertions below stay exact.
        assert (_rows_without_clock(show_xai)
                == _rows_without_clock(view_xai)), name
        day = next(r for r in view_xai if r["window"] == "day")
        if name == "valid":
            assert day["key_attribution_available"] is True
            assert day["attributed_usd"] == 2.0
        elif name == "absent":
            assert day["key_attribution_available"] is True
            assert day["attributed_usd"] == 0.0
        else:
            assert day["key_attribution_available"] is False
            assert day["attributed_usd"] is None


# ── pin: unsupported platform keeps legacy behaviour ─────────────────────

def test_unsupported_platform_legacy_sync_and_view_refuse(
        tmp_path, monkeypatch, capsys):
    from swarph_cli.commands.usage import _build_parser, _run_generation
    from swarph_cli.commands.usage import _run_sync
    from swarph_cli.usage import muse as muse_reader
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    monkeypatch.setattr(gen, "generations_supported", lambda: False)
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(tmp_path / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root)])
    assert _run_sync(args) == 0
    out = capsys.readouterr().out
    assert "unsupported platform, not committed" in out
    assert not _db_path(state_root).exists()

    view_args = parser.parse_args(
        ["generation", "--state-root", str(state_root)])
    assert _run_generation(view_args) == 2
    captured = capsys.readouterr()
    assert "no committed generation" in captured.err


# ── pin: in-memory view (no disk reads, no tempdir) ──────────────────────

def test_view_serves_rows_after_pool_files_deleted(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    before = json.loads(_generation(
        state_root, home, "--json").stdout)["rows"]
    assert before
    for name in ("openai.json", "opencode.json", "muse.json", "xai.json",
                 "claude.json", "google.json", "grok.json"):
        try:
            (usage_dir / name).unlink()
        except FileNotFoundError:
            pass
    after = _generation(state_root, home, "--json")
    assert after.returncode == 0, after.stderr
    assert json.loads(after.stdout)["rows"] == before


def test_derive_rows_uses_no_tempdir(tmp_path, monkeypatch):
    import tempfile
    state_root, home, _usage = _seeded_state(tmp_path)
    bundle = _read_bundle(state_root, 1)

    def boom(*args, **kwargs):
        raise AssertionError("TemporaryDirectory must not be used")

    monkeypatch.setattr(tempfile, "TemporaryDirectory", boom)
    monkeypatch.setattr(tempfile, "mkdtemp", boom)
    assert gen.derive_rows(bundle)


def test_collect_rows_in_memory_performs_no_usage_file_io(
        tmp_path, monkeypatch):
    import builtins
    import swarph_cli.usage.xai  # noqa: F401 - warm the lazy import first
    from swarph_cli.usage import collect_rows, load_pool_map
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(parents=True)
    pool_map = load_pool_map(None)
    moment = datetime.now(timezone.utc)
    read_at = _iso(moment - timedelta(minutes=30))
    resets = _iso(moment + timedelta(days=30))
    disk_doc = {"provider": "openai", "source": "disk", "read_at": read_at,
                "windows": {"week": {"used_percentage": 1.0,
                                     "resets_at": resets}}}
    (usage_dir / "openai.json").write_text(json.dumps(disk_doc),
                                           encoding="utf-8")
    staged = {"provider": "openai", "source": "staged", "read_at": read_at,
              "windows": {"week": {"used_percentage": 77.0,
                                   "resets_at": resets}}}
    documents = {name: None for name in
                 ("claude.json", "google.json", "muse.json", "grok.json",
                  "xai.json", "opencode.json", "openai.json")}
    documents["openai.json"] = staged

    real_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        try:
            text = str(file)
        except Exception:
            text = ""
        if "openai.json" in text or str(text).startswith(str(usage_dir)):
            raise AssertionError(f"disk read of {file}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(Path, "glob", lambda self, *a, **k: (_ for _ in ()
                                                             ).throw(
        AssertionError("glob must not run in memory mode")))
    rows = collect_rows(usage_dir=None, pool_map=pool_map,
                        now=datetime.now(timezone.utc),
                        documents=documents,
                        xai_key_map_info=("absent", None))
    openai = [r for r in rows if r["pool"] == "OpenAI"
              and r["status"] == "ok"]
    assert openai and openai[0]["used_pct"] == 77.0
    assert openai[0]["source"] == "staged"


# ── verifier additions: completed_at is load-bearing; view is pure ──────

def test_swapped_file_contents_fail_only_on_content_digest(
        tmp_path: Path):
    # Swap two present files' (content, sha256, length) inside the
    # store: every per-file check still passes, so only the name-bound
    # content digest recompute can catch this.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    timer = tmp_path / "timer.json"
    _write_timer(timer, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert proc.returncode == 0, proc.stderr
    with contextlib.closing(_db_connect(state_root)) as conn:
        first = conn.execute(
            "SELECT content, sha256, length FROM generation_files"
            " WHERE seq=1 AND kind='pool' AND name='openai.json'").fetchone()
        second = conn.execute(
            "SELECT content, sha256, length FROM generation_files"
            " WHERE seq=1 AND kind='pool' AND name='opencode.json'").fetchone()
        conn.execute(
            "UPDATE generation_files SET content=?, sha256=?, length=?"
            " WHERE seq=1 AND kind='pool' AND name='openai.json'", second)
        conn.execute(
            "UPDATE generation_files SET content=?, sha256=?, length=?"
            " WHERE seq=1 AND kind='pool' AND name='opencode.json'", first)
        conn.commit()

    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "digest" in view.stderr.lower(), view.stderr
    assert view.stdout == ""


def test_view_derives_rows_at_completed_at_not_wall_clock(tmp_path: Path):
    # Sync in the fake past: at completed_at the reading is 30 minutes old
    # (fresh); at any later wall clock it is years stale. The view must
    # still report it fresh with age ~0.5h, proving rows are derived at
    # completed_at, never at the reader's clock.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    _write_openai(usage_dir, "2019-12-31T23:30:00Z", "2020-01-31T00:00:00Z")
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 now="2020-01-01T00:00:00Z")
    assert proc.returncode == 0, proc.stderr

    view = _generation(state_root, home, "--json", now="2031-05-01T00:00:00Z")
    assert view.returncode == 0, view.stderr
    doc = json.loads(view.stdout)
    rows = [r for r in doc["rows"] if r.get("pool") == "OpenAI"]
    assert rows, doc
    assert all(r["stale"] is False for r in rows), rows
    assert all(abs(r["age_h"] - 0.5) < 0.05 for r in rows)


# ── pin: finding 1 — bootstrap recovery vs established-lost ──────────────

def _crash_first_sync_db(state_root: Path, kind: str) -> None:
    """Simulated kill points: partial first-sync states (finding 1).

    Every state holds NO committed history evidence: the next sync
    must recover and commit seq 1, and the view must serve it.
    """
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    db = usage_dir / "generations.db"
    if db.exists():
        db.unlink()
    if kind == "zero-byte":
        db.write_bytes(b"")
        return
    conn = sqlite3.connect(str(db))
    try:
        if kind == "meta-only":
            conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                         "value TEXT NOT NULL)")
        elif kind == "schema-version-only":
            conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                         "value TEXT NOT NULL)")
            conn.execute("INSERT INTO meta(key, value) VALUES "
                         "('schema_version', '4')")
        elif kind == "all-tables-no-rows":
            conn.executescript(gen._SCHEMA_DDL)
        elif kind == "no-sqlite-sequence":
            # The one handled foreign shape (only constructible by
            # hand): our own column sets without AUTOINCREMENT
            # tracking, so no high-water mark to read. A retired
            # per-row stream column here would NOT be handled — it
            # refuses at the gate instead of recovering.
            conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                         "value TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE generations(seq INTEGER PRIMARY KEY, "
                "generation_id TEXT NOT NULL UNIQUE, "
                "started_at TEXT NOT NULL, completed_at TEXT NOT NULL, "
                "content_digest TEXT NOT NULL, "
                "record_digest TEXT NOT NULL UNIQUE, "
                "prev_record_digest TEXT, pool_map_digest TEXT NOT NULL, "
                "pool_map_json TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE generation_files(seq INTEGER NOT NULL "
                "REFERENCES generations(seq), name TEXT NOT NULL, "
                "kind TEXT NOT NULL, state TEXT NOT NULL, sha256 TEXT, "
                "length INTEGER, content BLOB, invalid_reason TEXT, "
                "PRIMARY KEY(seq, kind, name))")
        else:  # pragma: no cover - unknown kill point
            raise AssertionError(kind)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("kind", ["zero-byte", "meta-only",
                                 "schema-version-only",
                                 "all-tables-no-rows",
                                 "no-sqlite-sequence"])
def test_bootstrap_crashed_first_sync_recovers(tmp_path: Path, kind: str):
    # UNBORN (no history evidence at all): the next sync recovers and
    # commits seq 1, and the view serves it.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    _crash_first_sync_db(state_root, kind)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (kind, proc.stdout, proc.stderr)
    match = GEN_LINE.search(proc.stdout)
    assert match and int(match.group(2)) == 1, (kind, proc.stdout)
    assert _latest_seq(state_root) == 1
    view = _generation(state_root, home)
    assert view.returncode == 0, (kind, view.stderr)
    assert GEN_VIEW.search(view.stdout), (kind, view.stdout)


def test_bootstrap_junk_bytes_stay_corrupt(tmp_path: Path):
    # Junk non-SQLite bytes are never UNBORN: rc 2 everywhere, forever.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "generations.db").write_bytes(b"\x00\x01not a database")
    _assert_refuses_everywhere(state_root, home,
                               sync_message="not a readable store")
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout


def test_bootstrap_established_lost_never_resets(tmp_path: Path):
    # ESTABLISHED-LOST: history evidence with anything else missing
    # refuses rc 2 on every surface, and a retry refuses again —
    # the store is never reinitialized.
    state_root, home, _usage = _seeded_state(tmp_path)
    with contextlib.closing(_db_connect(state_root)) as conn:
        conn.execute("DROP TABLE generations")
        conn.commit()
    _assert_refuses_everywhere(state_root, home)
    _assert_refuses_everywhere(state_root, home)

    state_root, home = tmp_path / "lost" / "state", tmp_path / "lost" / "home"
    home.mkdir(parents=True)
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    first = _sync(state_root, home, tmp_path / "nosessions")
    assert first.returncode == 0, (first.stdout, first.stderr)
    _db_exec(state_root, "DELETE FROM meta WHERE key='stream_id'")
    _assert_refuses_everywhere(state_root, home)
    _assert_refuses_everywhere(state_root, home)

    # Only the sqlite_sequence high-water mark survives (rows and stream
    # meta both deleted): that mark alone is committed-history evidence,
    # so the store is ESTABLISHED-LOST, never unborn — a classifier that
    # ignored the mark would silently reset and reuse seq 1.
    state_root, home = tmp_path / "mark" / "state", tmp_path / "mark" / "home"
    home.mkdir(parents=True)
    usage_dir = state_root / "usage"
    _write_openai(usage_dir, read_at, resets)
    first = _sync(state_root, home, tmp_path / "nosessions")
    assert first.returncode == 0, (first.stdout, first.stderr)
    with contextlib.closing(_db_connect(state_root)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF;")
        conn.execute("DELETE FROM generation_files")
        conn.execute("DELETE FROM generations")
        conn.execute("DELETE FROM meta WHERE key='stream_id'")
        conn.commit()
        mark = conn.execute(
            "SELECT seq FROM sqlite_sequence"
            " WHERE name='generations'").fetchone()
    assert mark and mark[0] >= 1, mark
    _assert_refuses_everywhere(state_root, home)
    _assert_refuses_everywhere(state_root, home)


def test_reader_snapshot_survives_writer_commit_and_checkpoint(
        tmp_path: Path):
    # Finding 2: the reader holds ONE read transaction across a writer
    # commit+checkpoint (TRUNCATE): paused after the generations SELECT,
    # it still verifies and serves ONLY the seq 1 snapshot, rc 0 — no
    # CorruptStateError. A fresh reader afterwards sees seq 2.
    from swarph_cli.usage import load_pool_map
    state_root, home, usage_dir = _seeded_state(tmp_path)
    reader = gen._connect_reader(_db_path(state_root))
    try:
        meta, gen_rows, file_rows, mark = gen._read_all(reader)
        assert [row[0] for row in gen_rows] == [1]
        pool_map = load_pool_map(None)
        staged = gen.stage_inputs(usage_dir, pool_map)
        entry = gen.commit(usage_dir, pool_map, gen.now(), staged)
        assert entry["seq"] == 2
        summary = gen._verify_loaded(meta, gen_rows, file_rows, mark,
                                     moment=gen.now())
        assert summary["latest_seq"] == 1
        files_by_seq: dict = {}
        for file_row in file_rows:
            files_by_seq.setdefault(file_row[0], []).append(file_row)
        wanted, wanted_files = gen._select_target(
            gen_rows, files_by_seq)
        _entry, bundle = gen._assemble_bundle(summary["stream_id"],
                                              wanted, wanted_files)
        assert bundle["seq"] == 1
        reader.execute("COMMIT;")
    finally:
        try:
            reader.close()
        except sqlite3.Error:
            pass
    fresh_entry, fresh_bundle = gen.load_committed(usage_dir)
    assert fresh_bundle["seq"] == 2


def test_precommit_ancestor_fsync_eio_fails_rc1_no_generation(
        tmp_path: Path, monkeypatch, capsys):
    # Finding 4: an EIO on the pre-commit ancestor barrier during a
    # CLI-path sync on a fresh root is rc 1 with no generation — the
    # sync prints its single null outcome and commits nothing. The
    # fault injection needs the in-process CLI path (a subprocess
    # cannot see the patched barrier).
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")

    def fail_barrier(path):
        raise OSError("injected ancestor EIO")

    monkeypatch.setattr(gen, "_fsync_dir", fail_barrier)
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(tmp_path / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root), "--json"])
    rc = _run_sync(args)
    captured = capsys.readouterr()
    assert rc == 1, (captured.out, captured.err)
    assert not GEN_LINE.search(captured.out), captured.out
    null_doc = json.loads(captured.out.strip().splitlines()[-1])
    assert null_doc == {"generation_id": None,
                        "reason": "commit failed"}, captured.out
    assert not (state_root / "usage" / "generations.db").exists()
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "no committed generation" in view.stderr


def test_orphan_file_row_refuses_everywhere(tmp_path: Path):
    # Finding 5: a generation_files row with no generation row (FK
    # check) refuses rc 2 on every surface.
    state_root, home, _usage = _seeded_state(tmp_path)
    _db_exec(state_root,
             "INSERT INTO generation_files(seq, name, kind, state)"
             " VALUES (99, 'evil.json', 'pool', 'absent')")
    _assert_refuses_everywhere(state_root, home,
                               sync_message="foreign_key_check")


def test_invalid_reason_update_breaks_digest_and_hides_reason(
        tmp_path: Path):
    # Finding 5: invalid_reason is digest-bound — an UPDATE that edits
    # it breaks record_digest (rc 2), and the tampered reason is never
    # emitted.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    (usage_dir).mkdir(parents=True, exist_ok=True)
    (usage_dir / "openai.json").write_text("{not json", encoding="utf-8")
    seed = _sync(state_root, home, tmp_path / "nosessions")
    assert seed.returncode == 0, (seed.stdout, seed.stderr)
    record = _read_bundle(state_root, 1)["files"]["openai.json"]
    assert record["state"] == "invalid"
    _db_exec(state_root,
             "UPDATE generation_files SET invalid_reason='DIFFERENT' "
             "WHERE seq=1 AND kind='pool' AND name='openai.json'")
    view = _generation(state_root, home, "--json")
    assert view.returncode == 2, view.stdout
    assert "digest" in view.stderr.lower(), view.stderr
    assert "DIFFERENT" not in view.stdout + view.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    assert "DIFFERENT" not in listing.stdout + listing.stderr
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "DIFFERENT" not in blocked.stdout + blocked.stderr


def test_reader_sees_live_wal_consistently(tmp_path: Path, monkeypatch):
    # Policy 3: a committed-but-uncheckpointed generation stays
    # visible: a reader in its own transaction serves the WAL
    # generation consistently, and the -wal bytes are unchanged after.
    # (The checkpoint-overlap snapshot pin is
    # test_reader_snapshot_survives_writer_commit_and_checkpoint.)
    state_root, home, usage_dir = _seeded_state(tmp_path)
    holder = sqlite3.connect(str(_db_path(state_root)))
    try:
        holder.execute("BEGIN;")
        holder.execute("SELECT count(*) FROM generations").fetchone()
        monkeypatch.setattr(gen, "_checkpoint_wal", lambda conn: None)
        second = _sync(state_root, home, tmp_path / "nosessions")
        assert second.returncode == 0, (second.stdout, second.stderr)
        assert GEN_LINE.search(second.stdout), second.stdout
        wal_path = usage_dir / "generations.db-wal"
        assert wal_path.exists(), "the uncheckpointed commit keeps a -wal"
        wal_bytes = wal_path.read_bytes()
        assert len(wal_bytes) > 0
        entry, bundle = gen.load_committed(usage_dir)
        assert bundle["seq"] == 2
        assert entry["generation_id"].endswith(":2")
        assert wal_path.read_bytes() == wal_bytes
        holder.execute("COMMIT;")
    finally:
        holder.close()


# ── pin: finding B — strict derived values + map duplicates ──────────────

def test_out_of_range_pool_values_quarantined_never_ok(tmp_path: Path):
    # Finding B: percentage/fraction inputs out of range (or deriving
    # a non-finite value) are NOT ok rows — derivation skips the
    # window exactly like a missing one, in show and view alike. The
    # evidence still commits (sync rc 0) and no Infinity/NaN token is
    # ever emitted.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    (usage_dir / "openai.json").write_text(json.dumps({
        "provider": "openai", "source": "test", "read_at": read_at,
        "windows": {"week": {"used_percentage": 150.0,
                             "resets_at": resets}}}), encoding="utf-8")
    (usage_dir / "google.json").write_text(json.dumps({
        "provider": "google-antigravity", "source": "test",
        "read_at": read_at,
        "quota": {"session": {"remaining_fraction": 1e308,
                              "reset_time": resets}}}), encoding="utf-8")
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "Infinity" not in proc.stdout and "-Infinity" not in proc.stdout
    assert _latest_seq(state_root) == 1

    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    assert "Infinity" not in view.stdout
    assert "-Infinity" not in view.stdout
    doc = json.loads(view.stdout)
    by_pool = {row["pool"]: row for row in doc["rows"]}
    assert by_pool["OpenAI"]["status"] == "missing", by_pool["OpenAI"]
    assert by_pool["OpenAI"]["used_pct"] is None
    assert by_pool["Antigravity"]["status"] == "missing"
    assert by_pool["Antigravity"]["used_pct"] is None
    show = _show(state_root, home, tmp_path / "nosessions", "--json")
    assert show.returncode == 0, show.stderr
    show_doc = json.loads(show.stdout)
    assert [r for r in show_doc["rows"]
            if r["pool"] in ("OpenAI", "Antigravity")] == [
        r for r in doc["rows"] if r["pool"] in ("OpenAI", "Antigravity")]


def test_dup_key_local_pool_map_fails_sync(tmp_path: Path):
    # Finding B: a dup-key .pools.local.json fails the sync as
    # pool-map-unreadable (rc 1) with no generation committed.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    (usage_dir / ".pools.local.json").write_text(
        '{"stale_after_hours": 6, "stale_after_hours": 6, "pools": []}',
        encoding="utf-8")
    proc = _sync(state_root, home, tmp_path / "nosessions", as_json=True)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "pool map unreadable" in proc.stderr
    assert "duplicate key" in proc.stderr, proc.stderr
    assert not _db_path(state_root).exists()
    null_doc = json.loads(proc.stdout.strip().splitlines()[-1])
    assert null_doc == {"generation_id": None,
                        "reason": "pool map unreadable"}


def test_stored_map_dup_member_refuses_view(tmp_path: Path):
    # Finding B: a duplicate pools member in a STORED pool map refuses
    # rc 2 — history parses the stored bytes with the same rejection.
    state_root, home, _usage = _seeded_state(tmp_path)

    def duplicate_pool(bundle):
        pool_map = dict(bundle["pool_map"])
        pools = list(pool_map["pools"])
        pools.append(dict(pools[0]))
        pool_map["pools"] = pools
        bundle["pool_map"] = pool_map
        bundle["pool_map_digest"] = gen.pool_map_digest(pool_map)
        return bundle

    _db_resign(state_root, 1, duplicate_pool)
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "duplicates pool" in view.stderr, view.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)


# ── pin: finding C — producer microsecond precision ─────────────────────

def test_codex_rollout_microsecond_pins(tmp_path: Path):
    # Finding C: genuine rollout inputs keep microseconds through the
    # real sync path — the committed view rows carry the exact read
    # and reset strings.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    base = datetime.now(timezone.utc).replace(microsecond=0)
    read_stamp = base.strftime("%Y-%m-%dT%H:%M:%S") + ".123456Z"
    reset_stamp = (base + timedelta(days=30)).strftime(
        "%Y-%m-%dT%H:%M:%S") + ".654321Z"
    target = sessions / "rollout-2026-01-01T00-00-00-gen.jsonl"
    target.write_text(json.dumps({
        "timestamp": read_stamp, "type": "token_count",
        "payload": {"rate_limits": {
            "primary": {"used_percent": 42.0, "window_minutes": 10080,
                        "resets_at": reset_stamp}}},
    }) + "\n", encoding="utf-8")
    moment = datetime.now(timezone.utc).timestamp()
    os.utime(target, (moment, moment))
    proc = _sync(state_root, home, sessions)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert _db_path(state_root).is_file()
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    rows = [r for r in json.loads(view.stdout)["rows"]
            if r.get("pool") == "OpenAI" and r["status"] == "ok"]
    assert rows, view.stdout
    assert all(r["read_at"] == read_stamp for r in rows), rows
    assert all(r["resets_at"] == reset_stamp for r in rows), rows
    raw = json.loads(
        (state_root / "usage" / "openai.json").read_text(encoding="utf-8"))
    assert raw["read_at"] == read_stamp, raw
    assert raw["windows"]["week"]["resets_at"] == reset_stamp, raw


def test_opencode_timer_microsecond_pins(tmp_path: Path):
    # Finding C: genuine opencode timer inputs keep microseconds —
    # whole-second timer bodies still render byte-identically (see the
    # unchanged whole-second pins elsewhere in this file).
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    base = datetime.now(timezone.utc).replace(microsecond=0)
    read_stamp = base.strftime("%Y-%m-%dT%H:%M:%S") + ".123456Z"
    reset_stamp = (base + timedelta(days=30)).strftime(
        "%Y-%m-%dT%H:%M:%S") + ".654321Z"
    timer = _write_timer(tmp_path / "timer.json", read_stamp, reset_stamp)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    rows = [r for r in json.loads(view.stdout)["rows"]
            if r.get("pool") == "opencode" and r["status"] == "ok"]
    assert rows, view.stdout
    assert all(r["read_at"] == read_stamp for r in rows), rows
    assert all(r["resets_at"] == reset_stamp for r in rows), rows


def test_same_second_microsecond_reads_both_advance(tmp_path: Path):
    # Finding C: two rollout readings in the same second differing
    # only in microseconds both advance — the second sync's view shows
    # the newer pct with the newer microsecond read_at.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    base = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = base.strftime("%Y-%m-%dT%H:%M:%S")
    resets_epoch = int((base + timedelta(days=30)).timestamp())
    target = sessions / "rollout-2026-01-01T00-00-00-gen.jsonl"
    target.write_text(_rate_limits_event(
        used_weekly=10.0, resets_epoch=resets_epoch,
        timestamp=stamp + ".111111Z") + "\n", encoding="utf-8")
    first = _sync(state_root, home, sessions)
    assert first.returncode == 0, (first.stdout, first.stderr)
    target.write_text(_rate_limits_event(
        used_weekly=20.0, resets_epoch=resets_epoch,
        timestamp=stamp + ".222222Z") + "\n", encoding="utf-8")
    moment = datetime.now(timezone.utc).timestamp()
    os.utime(target, (moment, moment))
    second = _sync(state_root, home, sessions)
    assert second.returncode == 0, (second.stdout, second.stderr)
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    rows = [r for r in json.loads(view.stdout)["rows"]
            if r.get("pool") == "OpenAI" and r["window"] == "week"]
    assert rows, view.stdout
    assert rows[0]["used_pct"] == 20.0, rows
    assert rows[0]["read_at"] == stamp + ".222222Z", rows


# ── pin: finding D — one outcome after the lock, primary rc kept ─────────

def _latest_generation_id(state_root: Path) -> str:
    with contextlib.closing(_db_connect_ro(state_root)) as conn:
        return conn.execute(
            "SELECT generation_id FROM generations ORDER BY seq DESC "
            "LIMIT 1").fetchone()[0]


def _in_process_sync(state_root: Path, monkeypatch, capsys,
                     fail_fsync=None, record=None):
    """Run the real sync body in-process (fault-injectable barriers)."""
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    # Fresh patches per call: a stacked fail-wrapper from an earlier
    # call in the same test must not leak into the delegate chain.
    monkeypatch.undo()
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(state_root.parent / "home"))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    if fail_fsync is not None:
        monkeypatch.setattr(gen, "_fsync_dir", fail_fsync)
    if record is not None:
        real_fsync = gen._fsync_dir
        real_insert = gen._insert_generation_row

        def spy_fsync(path):
            record.append(str(path))
            return real_fsync(path)

        def spy_insert(conn, **kwargs):
            record.append("INSERT generation")
            return real_insert(conn, **kwargs)

        monkeypatch.setattr(gen, "_fsync_dir", spy_fsync)
        monkeypatch.setattr(gen, "_insert_generation_row", spy_insert)
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(state_root.parent / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root), "--json"])
    rc = _run_sync(args)
    return rc, capsys.readouterr()


def test_unborn_retry_reruns_full_barriers(tmp_path: Path, monkeypatch,
                                           capsys):
    # Fix 2: fault-injected _fsync_dir failing on the 1st call, then on
    # retry failing on (i) parent, (ii) state, (iii) usage positions
    # => rc 1 each, zero generations; a clean retry then succeeds seq
    # 1. The retry re-runs the FULL barrier set, not just usage.
    state_root = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    def fail_first():
        state = {"n": 0}

        def fail(path):
            state["n"] += 1
            raise OSError("injected barrier EIO")
        return fail

    rc, captured = _in_process_sync(state_root, monkeypatch, capsys,
                                    fail_fsync=fail_first())
    assert rc == 1, (captured.out, captured.err)
    assert "Traceback" not in captured.err
    assert _zero_generations(state_root)

    for position in (1, 2, 3):
        # Fail only the Nth barrier call of this retry; every other
        # barrier delegates to the real dir fsync.
        import os as _os

        def fail_position(path, _position=position):
            fail_position.calls += 1
            if fail_position.calls == _position:
                raise OSError(f"injected barrier EIO at #{_position}")
            fd = _os.open(str(path),
                          _os.O_RDONLY | getattr(_os, "O_DIRECTORY", 0))
            try:
                _os.fsync(fd)
            finally:
                _os.close(fd)
        fail_position.calls = 0
        rc, captured = _in_process_sync(state_root, monkeypatch, capsys,
                                        fail_fsync=fail_position)
        assert rc == 1, (position, captured.out, captured.err)
        assert "Traceback" not in captured.err, (position, captured.err)
        assert _zero_generations(state_root), position

    trace: list = []
    rc, captured = _in_process_sync(state_root, monkeypatch, capsys,
                                    record=trace)
    assert rc == 0, (captured.out, captured.err)
    assert _latest_seq(state_root) == 1
    # The retry ran the full barrier set again (not just usage),
    # before the generation INSERT, in barrier order.
    # v8 Fix 3: the WHOLE ancestor chain, innermost first
    # (usage_dir, state_root, then every ancestor to the filesystem
    # root), re-proved on every attempt until the first durable
    # generation — before the generation INSERT.
    assert trace.index(str(usage_dir)) < trace.index(
        "INSERT generation"), trace
    assert trace.index(str(state_root)) < trace.index(
        "INSERT generation"), trace
    assert trace.index(str(state_root.parent)) < trace.index(
        "INSERT generation"), trace
    assert trace.index(str(usage_dir)) < trace.index(
        str(state_root)) < trace.index(str(state_root.parent)), trace
    # The chain walks past the state root to the filesystem root:
    # the pytest tmp_path itself is fsynced too.
    assert str(tmp_path) in trace, trace


def _zero_generations(state_root: Path) -> bool:
    db = _db_path(state_root)
    if not db.exists():
        return True
    with contextlib.closing(_db_connect_ro(state_root)) as conn:
        try:
            count = conn.execute(
                "SELECT count(*) FROM generations").fetchone()[0]
        except sqlite3.DatabaseError:
            return True
    return count == 0


def test_nested_state_root_barriers_cover_created_parents(
        tmp_path: Path, monkeypatch, capsys):
    # A5: a state root several levels deep — every ancestor CREATED by
    # this process chain gets its parent fsynced — and persistent EIO
    # fails rc 1 on the attempt AND on the retry (never rc 0).
    state_root = tmp_path / "n1" / "n2" / "state"
    home = tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    def always_fail(path):
        raise OSError("injected persistent barrier EIO")

    rc, captured = _in_process_sync(state_root, monkeypatch, capsys,
                                    fail_fsync=always_fail)
    assert rc == 1, (captured.out, captured.err)
    assert _zero_generations(state_root)
    rc, captured = _in_process_sync(state_root, monkeypatch, capsys,
                                    fail_fsync=always_fail)
    assert rc == 1, (captured.out, captured.err)
    assert _zero_generations(state_root)

    # The trace half runs on a FRESH nested root with no fixture
    # files at all (sync commits seq 1 with explicit-absence
    # evidence): the lock creates every ancestor, so the created
    # chain is full and every created parent must barrier-sync.
    fresh = tmp_path / "trace" / "n1" / "n2" / "state"
    trace: list = []
    rc, captured = _in_process_sync(fresh, monkeypatch, capsys,
                                    record=trace)
    assert rc == 0, (captured.out, captured.err)
    assert _latest_seq(fresh) == 1
    created = [tmp_path / "trace", tmp_path / "trace" / "n1",
               tmp_path / "trace" / "n1" / "n2", fresh,
               fresh / "usage"]
    for ancestor in created:
        assert str(ancestor.parent) in trace, (ancestor, trace)
    for barrier in (fresh.parent, fresh, fresh / "usage"):
        assert str(barrier) in trace, (barrier, trace)
    assert trace.index(str(fresh)) < trace.index(
        "INSERT generation"), trace


def _install_non_autoincrement_copy(state_root: Path, *,
                                     with_rows: bool) -> None:
    """Rebuild the store DDL without AUTOINCREMENT (hand-built shape).

    With rows: a consistent seq-1 backup that must refuse; without:
    a proven-empty schema that must normalize. The rebuilt table
    keeps the retired per-row stream column, so the with-rows shape
    exercises both the AUTOINCREMENT rule and the exact-shape rule.
    """
    db = _db_path(state_root)
    with contextlib.closing(_db_connect(state_root)) as conn:
        rows = conn.execute(
            "SELECT seq, generation_id, started_at,"
            " completed_at, content_digest, record_digest,"
            " prev_record_digest, pool_map_digest, pool_map_json"
            " FROM generations ORDER BY seq").fetchall()
        files = conn.execute(
            "SELECT seq, name, kind, state, sha256, length, content,"
            " invalid_reason FROM generation_files").fetchall()
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    stream = meta.get("stream_id", "")
    db.unlink()
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                     "value TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE generations(seq INTEGER PRIMARY KEY, "
            "generation_id TEXT NOT NULL UNIQUE, stream_id TEXT, "
            "started_at TEXT NOT NULL, completed_at TEXT NOT NULL, "
            "content_digest TEXT NOT NULL, "
            "record_digest TEXT NOT NULL UNIQUE, "
            "prev_record_digest TEXT, pool_map_digest TEXT NOT NULL, "
            "pool_map_json TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE generation_files(seq INTEGER NOT NULL "
            "REFERENCES generations(seq), name TEXT NOT NULL, "
            "kind TEXT NOT NULL, state TEXT NOT NULL, sha256 TEXT, "
            "length INTEGER, content BLOB, invalid_reason TEXT, "
            "PRIMARY KEY(seq, kind, name))")
        for key, value in meta.items():
            if with_rows or key == "schema_version":
                conn.execute("INSERT INTO meta(key, value) VALUES (?,?)",
                             (key, value))
        if with_rows:
            for row in rows:
                conn.execute(
                    "INSERT INTO generations VALUES "
                    "(?,?,?,?,?,?,?,?,?,?)",
                    (row[0], row[1], stream) + tuple(row[2:]))
            for file_row in files:
                conn.execute("INSERT INTO generation_files VALUES "
                             "(?,?,?,?,?,?,?,?)", tuple(file_row))
        conn.commit()
    finally:
        conn.close()


def test_non_autoincrement_store_refuses_everywhere(tmp_path: Path):
    # Fix 3 (v10 rewrite: no restore installation path anymore): a
    # hand-built consistent seq-1 store WITHOUT AUTOINCREMENT refuses
    # view/list/sync rc 2 — the reuse path from the audit is
    # impossible because admission itself refuses.
    state_root, home, _usage = _seeded_state(tmp_path)
    first_id = _latest_generation_id(state_root)
    _install_non_autoincrement_copy(state_root, with_rows=True)

    direct = _generation(state_root, home)
    assert direct.returncode == 2, direct.stdout
    assert "unsupported store DDL" in direct.stderr, direct.stderr
    assert _generation(state_root, home, "--list").returncode == 2
    assert _generation(state_root, home, "--seq", "1").returncode == 2
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "unsupported store DDL" in blocked.stderr
    assert first_id not in (direct.stdout + direct.stderr)


def test_empty_non_autoincrement_schema_normalizes_to_seq1(tmp_path: Path):
    # A2: a proven-empty schema (zero rows everywhere, no stream, no
    # mark) carrying exactly the one handled foreign shape — our own
    # column sets without AUTOINCREMENT — normalizes: the first
    # writer transaction drops + recreates our DDL and commits seq 1.
    # A retired per-row stream column is NOT handled (it refuses at
    # the gate — see the round-6 pins below), so this fixture carries
    # no stream column.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(usage_dir / "generations.db"))
    try:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                     "value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta(key, value) VALUES "
                     "('schema_version', '4')")
        conn.execute(
            "CREATE TABLE generations(seq INTEGER PRIMARY KEY, "
            "generation_id TEXT NOT NULL UNIQUE, "
            "started_at TEXT NOT NULL, completed_at TEXT NOT NULL, "
            "content_digest TEXT NOT NULL, "
            "record_digest TEXT NOT NULL UNIQUE, "
            "prev_record_digest TEXT, pool_map_digest TEXT NOT NULL, "
            "pool_map_json TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE generation_files(seq INTEGER NOT NULL "
            "REFERENCES generations(seq), name TEXT NOT NULL, "
            "kind TEXT NOT NULL, state TEXT NOT NULL, sha256 TEXT, "
            "length INTEGER, content BLOB, invalid_reason TEXT, "
            "PRIMARY KEY(seq, kind, name))")
        conn.commit()
    finally:
        conn.close()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    match = GEN_LINE.search(proc.stdout)
    assert match and int(match.group(2)) == 1, proc.stdout
    view = _generation(state_root, home)
    assert view.returncode == 0, view.stderr


def _write_handled_empty_schema_extra_meta(state_root: Path, *,
                                           not_null: bool) -> Path:
    """The handled foreign shape plus one extra meta column, proven empty.

    Stock-minus-AUTOINCREMENT generations, stock generation_files, no
    schema_version row, zero rows, no mark — but meta carries
    ``(extra, key, value)``: NOT NULL (the old rc 1 crash variant) or
    nullable (the old silent-admit variant). Both are foreign shapes
    and must refuse at the gate with zero effects.
    """
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    extra_def = "extra TEXT NOT NULL" if not_null else "extra TEXT"
    conn = sqlite3.connect(str(usage_dir / "generations.db"))
    try:
        conn.execute(f"CREATE TABLE meta({extra_def}, "
                     "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE generations(seq INTEGER PRIMARY KEY, "
            "generation_id TEXT NOT NULL UNIQUE, "
            "started_at TEXT NOT NULL, completed_at TEXT NOT NULL, "
            "content_digest TEXT NOT NULL, "
            "record_digest TEXT NOT NULL UNIQUE, "
            "prev_record_digest TEXT, pool_map_digest TEXT NOT NULL, "
            "pool_map_json TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE generation_files(seq INTEGER NOT NULL "
            "REFERENCES generations(seq), name TEXT NOT NULL, "
            "kind TEXT NOT NULL, state TEXT NOT NULL, sha256 TEXT, "
            "length INTEGER, content BLOB, invalid_reason TEXT, "
            "PRIMARY KEY(seq, kind, name))")
        conn.commit()
    finally:
        conn.close()
    return usage_dir


def test_empty_rebuild_extra_meta_not_null_refuses_gate(tmp_path: Path):
    # Round 7(a): empty store, no schema_version, stock-minus-
    # AUTOINCREMENT generations, meta(extra TEXT NOT NULL, key,
    # value): the writer keeps meta via CREATE TABLE IF NOT EXISTS,
    # so this shape must refuse rc 2 at the gate with zero effects —
    # never the old rc 1 (NOT NULL constraint failed: meta.extra)
    # after pool writes and roster PUTs. View/list refuse too.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema_extra_meta(
        state_root, not_null=True)
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


def test_empty_rebuild_extra_meta_nullable_refuses_gate(tmp_path: Path):
    # Round 7(b): same shape with a NULLABLE extra meta column: sync
    # refuses rc 2 with zero effects — the foreign column is never
    # silently admitted (no rc 0). View/list refuse too.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema_extra_meta(
        state_root, not_null=False)
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


def test_empty_rebuild_exact_meta_still_normalizes_to_seq1(tmp_path: Path):
    # Round 7(c) control: the legitimate EMPTY-REBUILD fixture (exact
    # meta key/value, stock-minus-AUTOINCREMENT) still normalizes and
    # mints seq 1.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema(state_root)
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    match = GEN_LINE.search(proc.stdout)
    assert match and int(match.group(2)) == 1, proc.stdout
    assert _generation(state_root, home).returncode == 0


# ── pin: round 6 Fix 1 — rebuild-gate precheck with zero effects ──────

def _gate_snapshot(state_root: Path) -> dict:
    """The state-tree snapshot minus the lock file the sync must take.

    A gate refusal performs ZERO effects (pool input files
    byte-identical, no refresh output written, no roster PUT, DB
    bytes identical) — but acquiring .sync.lock is not an effect of
    the gate, so the lock file itself is excluded, as is the real
    SQLite-managed -shm (engine bookkeeping the read-only view
    explicitly exempts; the main DB file stays byte-identical and
    is compared separately below). Only those two basenames are
    exempt: a newly created -wal must be EMPTY (allowed), a
    pre-existing -wal must be byte-identical, and everything else
    must match exactly (the caller compares against `before`).
    """
    return {key: value for key, value in _tree_snapshot(
        state_root).items() if Path(key).name != gen.LOCK_NAME
        and Path(key).name != "generations.db-shm"}


def _assert_gate_refusal_zero_effects(state_root: Path, home: Path,
                                      sessions: Path, *,
                                      sync_message: str | None = None,
                                      ) -> None:
    """The sync gate refuses rc 2 with exactly one null JSON outcome.

    Pins the zero-effects contract: usage-tree bytes identical,
    roster stub received NO PUT, DB bytes identical — and view/list
    refuse too.
    """
    server, thread, puts, url = _start_gateway("ok")
    try:
        before = _gate_snapshot(state_root)
        db_before = _db_path(state_root).read_bytes()
        blocked = _sync(state_root, home, sessions, as_json=True,
                        gateway=url, token=True)
        assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
        assert "Traceback" not in blocked.stderr, blocked.stderr
        assert not GEN_LINE.search(blocked.stdout), blocked.stdout
        tuples = [json.loads(line) for line in blocked.stdout.splitlines()
                  if line.startswith("{")]
        assert len(tuples) == 1, blocked.stdout
        assert tuples[0] == {"generation_id": None,
                             "reason": "generation state corrupt"}, (
            blocked.stdout)
        if sync_message is not None:
            assert sync_message in blocked.stderr, blocked.stderr
        assert puts == [], puts
        after = _gate_snapshot(state_root)
        wal_key = str(_db_path(state_root).relative_to(
            state_root)) + "-wal"
        if wal_key not in before:
            # Logically read-only: a newly created -wal is allowed
            # only when EMPTY; a pre-existing -wal must be
            # byte-identical (covered by the equality below).
            wal_file = state_root / wal_key
            if wal_file.exists():
                assert wal_file.read_bytes() == b"", wal_file.stat()
            after.pop(wal_key, None)
        assert after == before
        assert _db_path(state_root).read_bytes() == db_before
    finally:
        _stop_gateway(server)
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "Traceback" not in view.stderr, view.stderr
    assert _generation(state_root, home, "--list").returncode == 2


def _write_handled_empty_schema(state_root: Path,
                                schema_version: str = "4") -> Path:
    """The one handled foreign shape, proven empty.

    Our own column sets without AUTOINCREMENT on the generations
    table, bootstrap-only meta, zero rows, no mark: the ONLY foreign
    shape the gate's rebuild exemption admits.
    """
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(usage_dir / "generations.db"))
    try:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                     "value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta(key, value) VALUES "
                     "('schema_version', ?)", (schema_version,))
        conn.execute(
            "CREATE TABLE generations(seq INTEGER PRIMARY KEY, "
            "generation_id TEXT NOT NULL UNIQUE, "
            "started_at TEXT NOT NULL, completed_at TEXT NOT NULL, "
            "content_digest TEXT NOT NULL, "
            "record_digest TEXT NOT NULL UNIQUE, "
            "prev_record_digest TEXT, pool_map_digest TEXT NOT NULL, "
            "pool_map_json TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE generation_files(seq INTEGER NOT NULL "
            "REFERENCES generations(seq), name TEXT NOT NULL, "
            "kind TEXT NOT NULL, state TEXT NOT NULL, sha256 TEXT, "
            "length INTEGER, content BLOB, invalid_reason TEXT, "
            "PRIMARY KEY(seq, kind, name))")
        conn.commit()
    finally:
        conn.close()
    return usage_dir


def test_empty_non_autoincrement_bad_schema_version_refuses_gate(
        tmp_path: Path):
    # Fix 1(a): empty non-AUTOINCREMENT + schema_version='999' is NOT
    # the handled shape — schema_version must be ABSENT or exactly
    # the supported version to enter the rebuild exemption. The gate
    # refuses rc 2 BEFORE any effect (no refresh write, no push, no
    # DB change), with exactly one null JSON outcome.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema(state_root, "999")
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="schema_version")


def _write_current_empty_schema(state_root: Path) -> Path:
    """An empty v-current store: our DDL, bootstrap-only meta."""
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(usage_dir / "generations.db"))
    try:
        conn.executescript(gen._SCHEMA_DDL)
        conn.execute("INSERT INTO meta(key, value) VALUES "
                     "('schema_version', '4')")
        conn.commit()
    finally:
        conn.close()
    return usage_dir


def test_empty_autoincrement_retired_stream_column_refuses_gate(
        tmp_path: Path):
    # Fix 1(b): empty AUTOINCREMENT + a retired per-row stream_id
    # column on generations is NOT normalized by the writer — the
    # gate refuses rc 2 with zero effects. Same for a retired
    # stream_id column on generation_files.
    for table in ("generations", "generation_files"):
        state_root = tmp_path / table / "state"
        home = tmp_path / table / "home"
        home.mkdir(parents=True)
        read_at = _iso(datetime.now(timezone.utc)
                       - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        usage_dir = _write_current_empty_schema(state_root)
        with contextlib.closing(sqlite3.connect(str(usage_dir / "generations.db"))) as conn:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN stream_id TEXT")
            conn.commit()
        _write_openai(usage_dir, read_at, resets)
        _assert_gate_refusal_zero_effects(
            state_root, home, tmp_path / "nosessions",
            sync_message="unsupported shape")


# ── pin: round 6 Fix 2 — high-water mark on empty stores ──────────────

def test_empty_store_negative_mark_refuses_gate(tmp_path: Path):
    # Fix 2: an empty (zero-generation) store whose sqlite_sequence
    # mark is -1 refuses rc 2 at the gate with zero effects — view
    # and list refuse too. Only ABSENT or exactly 0 admits.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_current_empty_schema(state_root)
    with contextlib.closing(sqlite3.connect(str(usage_dir / "generations.db"))) as conn:
        conn.execute("INSERT INTO sqlite_sequence(name, seq)"
                     " VALUES ('generations', -1)")
        conn.commit()
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="empty store")


def test_empty_store_absent_or_zero_mark_mints_seq1(tmp_path: Path):
    # Fix 2 controls: an empty v-current store with an ABSENT mark
    # (sqlite_sequence table exists but empty, as our DDL leaves it)
    # or exactly 0 admits and mints seq 1.
    for name, mark in (("absent", None), ("zero", 0)):
        state_root = tmp_path / name / "state"
        home = tmp_path / name / "home"
        home.mkdir(parents=True)
        read_at = _iso(datetime.now(timezone.utc)
                       - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        usage_dir = _write_current_empty_schema(state_root)
        if mark is not None:
            with contextlib.closing(sqlite3.connect(
                    str(usage_dir / "generations.db"))) as conn:
                conn.execute("INSERT INTO sqlite_sequence(name, seq)"
                             " VALUES ('generations', ?)", (mark,))
                conn.commit()
        _write_openai(usage_dir, read_at, resets)
        proc = _sync(state_root, home, tmp_path / "nosessions")
        assert proc.returncode == 0, (name, proc.stdout, proc.stderr)
        match = GEN_LINE.search(proc.stdout)
        assert match and int(match.group(2)) == 1, (name, proc.stdout)
        assert _generation(state_root, home).returncode == 0, name


def test_unknown_meta_key_empty_db_refuses_everywhere(tmp_path: Path):
    # A2: UNKNOWN meta keys with no rows are NOT unborn => rc 2 on
    # every surface (never sync 0 then corrupt-view). v10: the retired
    # rotation keys are unknown keys too — a DB carrying rotation
    # metadata is inconsistent/unsupported, never silently honoured.
    cases = ([("schema_version", "4"), ("mystery", "x")],
             [("previous_stream_id", "deadbeef")],
             [("schema_version", "4"),
              ("stream_id", "abc"),
              ("current_stream_id", "abc")])
    for index, meta_rows in enumerate(cases):
        name = f"case{index}-{meta_rows[0][0]}"
        state_root = tmp_path / name / "state"
        home = tmp_path / name / "home"
        home.mkdir(parents=True)
        usage_dir = state_root / "usage"
        usage_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(_db_connect(state_root)) as conn:
            conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                         "value TEXT NOT NULL)")
            conn.executemany("INSERT INTO meta(key, value) VALUES (?,?)",
                             meta_rows)
            conn.commit()
        view = _generation(state_root, home)
        assert view.returncode == 2, (name, view.stdout)
        assert "Traceback" not in view.stderr, (name, view.stderr)
        assert _generation(state_root, home, "--list").returncode == 2
        blocked = _sync(state_root, home, tmp_path / "nosessions",
                        as_json=True)
        assert blocked.returncode == 2, (name, blocked.stdout,
                                         blocked.stderr)
        assert not GEN_LINE.search(blocked.stdout), blocked.stdout


def test_foreign_extra_table_refuses_everywhere(tmp_path: Path):
    # A2: a foreign extra table is not our store => rc 2 everywhere.
    state_root, home, _usage = _seeded_state(tmp_path)
    _db_exec(state_root, "CREATE TABLE evil(x TEXT)")
    _assert_refuses_everywhere(state_root, home)


def test_sqlite_sequence_mark_mismatch_refuses(tmp_path: Path):
    # A2: exactly ONE high-water authority — mark < max and mark > max
    # (rows deleted) both refuse instead of restarting over history.
    state_root, home, _usage = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    assert _latest_seq(state_root) == 2
    _db_exec(state_root,
             "UPDATE sqlite_sequence SET seq=1 WHERE name='generations'")
    _assert_refuses_everywhere(state_root, home)

    state_root, home = tmp_path / "high" / "state", tmp_path / "high" / "home"
    home.mkdir(parents=True)
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    with contextlib.closing(_db_connect(state_root)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF;")
        conn.execute("DELETE FROM generation_files WHERE seq=2")
        conn.execute("DELETE FROM generations WHERE seq=2")
        conn.commit()
    _assert_refuses_everywhere(state_root, home)


def test_unreadable_reason_update_breaks_digest(tmp_path: Path):
    # Fix 4: invalid_reason is digest-bound for state=unreadable too —
    # an UPDATE tampering it breaks record_digest (rc 2), and the
    # tampered reason is never emitted (mirror of the invalid pin).
    state_root, home, _usage = _seeded_state(tmp_path)

    def to_unreadable(bundle):
        bundle["files"]["claude.json"] = {
            "kind": "pool", "state": "unreadable",
            "unreadable": "ORIGINAL"}
        return bundle

    # Re-sign first (the read inside must see a consistent store),
    # then bring the file row to the re-signed shape.
    _db_resign(state_root, 1, to_unreadable)
    _db_exec(state_root,
             "UPDATE generation_files SET state='unreadable', sha256=NULL,"
             " length=NULL, content=NULL, invalid_reason='ORIGINAL'"
             " WHERE seq=1 AND kind='pool' AND name='claude.json'")
    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    assert json.loads(view.stdout)["generation"]["files"][
        "claude.json"]["state"] == "unreadable"
    _db_exec(state_root,
             "UPDATE generation_files SET invalid_reason='DIFFERENT' "
             "WHERE seq=1 AND kind='pool' AND name='claude.json'")
    tampered = _generation(state_root, home, "--json")
    assert tampered.returncode == 2, tampered.stdout
    assert "digest" in tampered.stderr.lower(), tampered.stderr
    assert "DIFFERENT" not in tampered.stdout + tampered.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    assert "DIFFERENT" not in listing.stdout + listing.stderr
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "DIFFERENT" not in blocked.stdout + blocked.stderr


def test_present_row_with_reason_refuses_despite_resign(tmp_path: Path):
    # A1: a present/absent row carrying a reason is a SHAPE refusal
    # even when the attacker re-signs the digest around it.
    state_root, home, _usage = _seeded_state(tmp_path)
    _entry, bundle = gen.load_committed(state_root / "usage", seq=1)
    entries = {}
    for name, record in (list(bundle["files"].items())
                         + list(bundle["inputs"].items())):
        entries[name] = (record["kind"], record["state"],
                         record.get("sha256"), record.get("length"),
                         "SNEAKY" if name == "openai.json" else None)
    body = gen._record_body(
        stream_id=bundle["stream_id"],
        generation_id=bundle["generation_id"],
        started_at=bundle["started_at"],
        completed_at=bundle["completed_at"],
        prev_record_digest=bundle["prev_record_digest"],
        pool_map_digest=bundle["pool_map_digest"],
        pool_map=bundle["pool_map"], file_entries=entries,
        content_digest=bundle["content_digest"])
    _db_exec(state_root,
             "UPDATE generation_files SET invalid_reason='SNEAKY' "
             "WHERE seq=1 AND kind='pool' AND name='openai.json'")
    _db_exec(state_root, "UPDATE generations SET record_digest=? "
                         "WHERE seq=1", (gen.record_digest_of(body),))
    view = _generation(state_root, home, "--json")
    assert view.returncode == 2, view.stdout
    assert "carries a reason" in view.stderr, view.stderr
    assert "SNEAKY" not in view.stdout + view.stderr
    assert _generation(state_root, home, "--list").returncode == 2
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "SNEAKY" not in blocked.stdout + blocked.stderr


def test_orphan_file_rows_without_generations_refuse(tmp_path: Path):
    # A2: file rows with zero generation rows are history evidence,
    # not an unborn store — DROP TABLE generations refuses everywhere.
    state_root, home, _usage = _seeded_state(tmp_path)
    # Leave ONLY the file rows: no generation rows, no stream keys,
    # no high-water mark — this must refuse (FK check and the orphan
    # file-rows guard agree), never reset as unborn over history.
    with contextlib.closing(_db_connect(state_root)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF;")
        conn.execute("DELETE FROM generations")
        conn.execute("DELETE FROM meta WHERE key='stream_id'")
        conn.execute("DELETE FROM sqlite_sequence WHERE name="
                     "'generations'")
        conn.commit()
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert _generation(state_root, home, "--list").returncode == 2
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "Traceback" not in blocked.stderr


def test_marker_lstat_eio_refuses_everywhere(tmp_path: Path, monkeypatch,
                                             capsys):
    # A4: marker presence via lstat — ONLY ENOENT means absent. Any
    # other OSError (EIO) refuses rc 2 on every surface (never an
    # admitted pending view).
    import errno as _errno
    state_root, home, usage_dir = _seeded_state(tmp_path)
    real_lstat = os.lstat

    def boom_lstat(path):
        if str(path).endswith(gen.RESTORE_MARKER):
            raise OSError(_errno.EIO, "injected marker stat EIO")
        return real_lstat(path)

    monkeypatch.setattr(os, "lstat", boom_lstat)
    with pytest.raises(gen.CorruptStateError):
        gen.load_committed(usage_dir)
    with pytest.raises(gen.CorruptStateError):
        gen.list_generations(usage_dir)
    with pytest.raises(gen.CorruptStateError):
        gen.check_syncable(usage_dir)
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(tmp_path / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root)])
    assert _run_sync(args) == 2
    assert "Traceback" not in capsys.readouterr().err
    monkeypatch.undo()
    assert _generation(state_root, home).returncode == 0


def test_generation_help_documents_unsupported_recovery(tmp_path: Path):
    # v10: whole-store replacement/rewind is UNSUPPORTED — the
    # generation --help names the recovery procedure instead
    # (whitespace-normalized: argparse reflows the help text), and the
    # retired --restore-mark/--restore-rotate flags are gone.
    proc = _cli("generation", "--help", state_root=tmp_path / "state",
                home=tmp_path / "home")
    assert proc.returncode == 0, proc.stderr
    text = " ".join(proc.stdout.split())
    assert "UNSUPPORTED" in text, proc.stdout
    assert "fresh" in text.lower(), proc.stdout
    assert "rebind" in text, proc.stdout
    assert "--restore-mark" not in proc.stdout, proc.stdout
    assert "--restore-rotate" not in proc.stdout, proc.stdout


def _write_pool_override(usage_dir: Path, mutate) -> dict:
    """Write a .pools.local.json derived from the packaged map."""
    from swarph_cli.usage import load_pool_map
    mapping = load_pool_map(None)
    mutate(mapping)
    (usage_dir / ".pools.local.json").write_text(json.dumps(mapping),
                                                 encoding="utf-8")
    return mapping


def test_reserved_and_hidden_pool_names_refused(tmp_path: Path):
    # A6: input-kind names are disjoint from pool filenames — a map
    # listing xai-key-map.json or .hidden.json as a pool file is
    # invalid BEFORE staging/push (sync rc 1 pool-map class, nothing
    # committed).
    for bad in ("xai-key-map.json", ".hidden.json"):
        state_root = tmp_path / bad.replace(".", "_") / "state"
        home = tmp_path / bad.replace(".", "_") / "home"
        home.mkdir(parents=True)
        usage_dir = state_root / "usage"
        usage_dir.mkdir(parents=True, exist_ok=True)
        read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _write_openai(usage_dir, read_at, resets)
        _write_pool_override(
            usage_dir,
            lambda mapping, _bad=bad: mapping["pools"][0][
                "files"].append(_bad))
        proc = _sync(state_root, home, tmp_path / "nosessions",
                     as_json=True)
        assert proc.returncode == 1, (bad, proc.stdout, proc.stderr)
        assert "pool map unreadable" in proc.stderr, proc.stderr
        assert "Traceback" not in proc.stderr
        assert not _db_path(state_root).exists(), bad

    # The same file listed by TWO pools is a duplicate across pools.
    state_root = tmp_path / "dup" / "state"
    home = tmp_path / "dup" / "home"
    home.mkdir(parents=True)
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    _write_openai(usage_dir, read_at, resets)

    def add_cross_pool_dup(mapping):
        mapping["pools"][1]["files"].append(
            mapping["pools"][0]["files"][0])

    _write_pool_override(usage_dir, add_cross_pool_dup)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "already listed" in proc.stderr, proc.stderr


def test_stored_reserved_pool_name_refuses_history(tmp_path: Path):
    # A6: a stored pool map listing a reserved name refuses history
    # rc 2 (same schema function as the input read).
    state_root, home, _usage = _seeded_state(tmp_path)
    _entry, bundle = gen.load_committed(state_root / "usage", seq=1)
    bundle["pool_map"]["pools"][0]["files"].append("xai-key-map.json")
    map_digest = gen.pool_map_digest_of(bundle["pool_map"])
    bundle["pool_map_digest"] = map_digest
    entries = {}
    for name, record in list(bundle["files"].items()
                             ) + list(bundle["inputs"].items()):
        state = record.get("state")
        entries[name] = (record["kind"], state,
                         record.get("sha256"), record.get("length"),
                         record.get("invalid")
                         if state == "invalid"
                         else record.get("unreadable")
                         if state == "unreadable" else None)
    body = gen._record_body(
        stream_id=bundle["stream_id"],
        generation_id=bundle["generation_id"],
        started_at=bundle["started_at"],
        completed_at=bundle["completed_at"],
        prev_record_digest=bundle["prev_record_digest"],
        pool_map_digest=map_digest,
        pool_map=bundle["pool_map"], file_entries=entries,
        content_digest=bundle["content_digest"])
    _db_exec(state_root,
             "UPDATE generations SET pool_map_digest=?, pool_map_json=?,"
             " record_digest=? WHERE seq=1",
             (map_digest, json.dumps(bundle["pool_map"], sort_keys=True,
                                    separators=(",", ":")),
              gen.record_digest_of(body)))
    view = _generation(state_root, home, "--json")
    assert view.returncode == 2, view.stdout
    assert "reserved input name" in view.stderr, view.stderr
    assert _generation(state_root, home, "--list").returncode == 2
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)


def test_provider_fallback_ignores_reserved_input_name(tmp_path: Path):
    # A6: a fallback candidate with the reserved xAI input name is not
    # staged as a pool file — it is the input, handled once — while
    # the genuine xAI flow is unaffected.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    _write_xai(usage_dir, read_at)
    (usage_dir / "xai-key-map.json").write_text(json.dumps({
        "provider": "xai-api",
        "this": "is not a valid key map"}), encoding="utf-8")
    (usage_dir / "xai-key-map.json").chmod(0o600)
    timer = _write_timer(tmp_path / "timer.json", read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    bundle = _read_bundle(state_root, 1)
    assert "xai-key-map.json" not in bundle["files"]
    assert bundle["inputs"]["xai-key-map.json"]["state"] == "invalid"


def test_overflow_stale_after_hours_degrades_cleanly(tmp_path: Path):
    # A6: a 10**400 stale_after_hours (map-level AND per-pool) refuses
    # CLEANLY — no OverflowError traceback on any path; sync keeps its
    # rc, view is rc 0 with the pool non-ok, matching show.
    huge = int("1" + "0" * 400)
    for scope in ("map", "pool"):
        state_root = tmp_path / scope / "state"
        home = tmp_path / scope / "home"
        home.mkdir(parents=True)
        usage_dir = state_root / "usage"
        read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _write_openai(usage_dir, read_at, resets)

        def mutate(mapping, _scope=scope, _huge=huge):
            if _scope == "map":
                # The packaged pools all carry their own threshold,
                # which shadows the default: strip them so the map
                # default is what every pool derives from.
                mapping["stale_after_hours"] = _huge
                for pool in mapping["pools"]:
                    pool.pop("stale_after_hours", None)
            else:
                pool = next(p for p in mapping["pools"]
                            if "openai.json" in (p.get("files") or []))
                pool["stale_after_hours"] = _huge

        _write_pool_override(usage_dir, mutate)
        timer = _write_timer(tmp_path / f"{scope}-timer.json", read_at,
                             resets)
        proc = _sync(state_root, home, tmp_path / "nosessions",
                     opencode_file=timer)
        assert proc.returncode == 0, (scope, proc.stdout, proc.stderr)
        assert "Traceback" not in proc.stdout + proc.stderr, scope
        show = _show(state_root, home, tmp_path / "nosessions",
                     "--json", opencode_file=timer)
        assert show.returncode == 0, (scope, show.stderr)
        assert "Traceback" not in show.stdout + show.stderr, scope
        view = _generation(state_root, home, "--json")
        assert view.returncode == 0, (scope, view.stderr)
        assert "Traceback" not in view.stdout + view.stderr, scope
        show_rows = {r["pool"]: r
                     for r in json.loads(show.stdout)["rows"]}
        view_rows = {r["pool"]: r
                     for r in json.loads(view.stdout)["rows"]}
        assert show_rows and view_rows, scope
        assert show_rows.keys() == view_rows.keys(), scope
        # Map scope: every pool WITH a reading degrades to
        # always-STALE (no traceback). Pool scope: the overflowing
        # pool degrades while fresh pools stay ok. Pools without
        # files stay missing in both.
        openai_rows = [r for r in view_rows.values()
                       if r["pool"] == "OpenAI"]
        assert openai_rows, scope
        for row in view_rows.values():
            if row["status"] == "missing":
                continue
            if scope == "map" or row["pool"] == "OpenAI":
                assert row["status"] == "stale", (scope, row)
                assert row["stale"] is True, (scope, row)

    # A huge int producer field inside a pool FILE stages as invalid
    # evidence, never a traceback, with show/view parity.
    state_root = tmp_path / "file" / "state"
    home = tmp_path / "file" / "home"
    home.mkdir(parents=True)
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "openai.json").write_text(json.dumps({
        "provider": "openai", "source": "test", "read_at": read_at,
        "windows": {"week": {"used_percentage": huge,
                             "resets_at": resets}}}),
        encoding="utf-8")
    # A static timer: show refreshes opencode.json at display time, so
    # both surfaces must read the same fixture (a live host timer
    # would tick between the two reads).
    file_timer = _write_timer(tmp_path / "file-timer.json", read_at,
                              resets)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=file_timer)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "Traceback" not in proc.stdout + proc.stderr
    show = _show(state_root, home, tmp_path / "nosessions", "--json",
                 opencode_file=file_timer)
    view = _generation(state_root, home, "--json")
    assert show.returncode == 0 and view.returncode == 0
    assert "Traceback" not in show.stdout + show.stderr
    assert "Traceback" not in view.stdout + view.stderr
    # Clock-parity exclusion route (see _rows_without_clock).
    assert (_rows_without_clock(json.loads(show.stdout)["rows"])
            == _rows_without_clock(json.loads(view.stdout)["rows"]))


def test_duplicate_uuid_key_map_is_invalid_everywhere(tmp_path: Path):
    # A7: duplicate keys are rejected BEFORE canonicalizing — a
    # dup-UUID map is invalid state, never last-wins
    # present-with-attribution. Show AND view agree (unattributed),
    # and the staged record is invalid with its reason bound.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    _write_xai(usage_dir, read_at)
    # Exact duplicate keys (null then valid): last-wins parsing would
    # yield present-with-attribution; dup rejection yields invalid.
    dup = _KEY_UUIDS[0]
    payload = "{\"" + dup + "\": null, \"" + dup + "\": \"gridiron\"}"
    _write_key_map(usage_dir, payload)
    timer = _write_timer(tmp_path / "timer.json", read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)

    bundle = _read_bundle(state_root, 1)
    key_record = bundle["inputs"]["xai-key-map.json"]
    assert key_record["state"] == "invalid", key_record
    assert key_record.get("invalid"), key_record

    show_xai, view_xai = _xai_rows(state_root, home,
                                  tmp_path / "nosessions", timer)
    # Clock-parity exclusion route (see _rows_without_clock): the
    # duplicate-UUID verdict assertions below stay exact.
    assert _rows_without_clock(show_xai) == _rows_without_clock(view_xai)
    day = next(r for r in view_xai if r["window"] == "day")
    assert day["key_attribution_available"] is False
    assert day["attributed_usd"] is None


def test_corrupt_plus_release_failure_single_null_rc2(
        tmp_path, monkeypatch, capsys):
    # Finding D: a corrupt-state refusal (rc 2) plus an injected
    # lock-release OSError keeps rc EXACTLY 2 with exactly ONE null
    # JSON outcome — the release failure is a stderr cleanup note only.
    rc, state_root, home = _run_sync_in_process(tmp_path, monkeypatch)
    assert rc == 0
    capsys.readouterr()
    with open(_db_path(state_root), "wb") as handle:
        handle.write(b"\x00\x01not a database")

    def fail_release(_handle):
        raise OSError("injected lock release failure")

    monkeypatch.setattr(gen, "_flock_release", fail_release)
    parser_rc = _run_sync_in_process(tmp_path, monkeypatch, "--json")
    rc, _state, _home = parser_rc
    captured = capsys.readouterr()
    assert rc == 2, (captured.out, captured.err)
    assert not GEN_LINE.search(captured.out), captured.out
    tuples = [json.loads(line) for line in captured.out.splitlines()
              if line.startswith("{")]
    assert len(tuples) == 1, captured.out
    assert tuples[0] == {"generation_id": None,
                         "reason": "generation state corrupt"}, captured.out
    assert "cannot release lock" in captured.err, captured.err


# ── pin: v8 Fix 3 + v9 B4 — whole chain re-proved on retry ────────────────

def _in_process_sync_with_hook(state_root: Path, monkeypatch, capsys,
                               hook):
    """Like _in_process_sync, but hook(path, record, real_fsync) runs
    on every barrier fsync (it may record and/or raise)."""
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    monkeypatch.undo()
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(state_root.parent / "home"))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    record: list = []
    real_fsync = gen._fsync_dir

    def hooked(path):
        record.append(str(path))
        return hook(path, record, real_fsync)

    monkeypatch.setattr(gen, "_fsync_dir", hooked)
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(state_root.parent / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root), "--json"])
    return _run_sync(args), capsys.readouterr(), record


def test_whole_chain_reproved_despite_created_parents(
        tmp_path: Path, monkeypatch, capsys):
    # v8 Fix 3 + v9 B4 exact shape: fresh root/a/b/state (root EXISTS,
    # nothing else does), persistent EIO ONLY at the highest existing
    # ancestor (root), keyed by PATH. Attempt 1 rc 1, RETRY rc 1, zero
    # generations — and both traces re-prove root AND a/ (not skipped
    # because the failed attempt lock-created them). A clean run then
    # commits seq 1. No fixture files: the sync stages explicit-absence
    # evidence, so the lock creates the whole chain.
    import os as _os
    root = tmp_path
    state_root = tmp_path / "a" / "b" / "state"
    home = tmp_path / "home"
    home.mkdir()
    ancestor_a = tmp_path / "a"

    def hook(path, record, real):
        if str(path) == str(root):
            raise OSError("injected persistent EIO at highest ancestor")
        fd = _os.open(str(path),
                      _os.O_RDONLY | getattr(_os, "O_DIRECTORY", 0))
        try:
            _os.fsync(fd)
        finally:
            _os.close(fd)

    rc, captured, first = _in_process_sync_with_hook(
        state_root, monkeypatch, capsys, hook)
    assert rc == 1, (captured.out, captured.err)
    assert "Traceback" not in captured.err, captured.err
    assert _zero_generations(state_root)
    assert str(root) in first, first
    assert str(ancestor_a) in first, first

    rc, captured, second = _in_process_sync_with_hook(
        state_root, monkeypatch, capsys, hook)
    assert rc == 1, (captured.out, captured.err)
    assert "Traceback" not in captured.err, captured.err
    assert _zero_generations(state_root)
    assert str(root) in second, second
    # The retry re-proves a/ even though the failed attempt created
    # it — presence/existence is never the criterion.
    assert str(ancestor_a) in second, second

    rc, captured = _in_process_sync(state_root, monkeypatch, capsys)
    assert rc == 0, (captured.out, captured.err)
    assert _latest_seq(state_root) == 1


# ── pin: v8 Fix 4 — exactly one integer sqlite_sequence mark ──────────────

def test_second_sqlite_sequence_row_refuses(tmp_path: Path):
    # A second mark row (any name) refuses rc 2 on every surface —
    # the audit's shape is constructed exactly this way (a PK would
    # forbid a second 'generations' row, so the extra row carries
    # another name).
    state_root, home, _usage = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    assert _latest_seq(state_root) == 2
    _db_exec(state_root,
             "INSERT INTO sqlite_sequence(name, seq) VALUES ('other', 1)")
    _assert_refuses_everywhere(state_root, home,
                               sync_message="exactly one row")


def test_sqlite_sequence_value_mismatch_refuses(tmp_path: Path):
    # The mark must equal max(seq) as a type-strict int: a replaced
    # value (99 with max 2) and a non-int mark (TEXT) both refuse
    # rc 2 everywhere.
    state_root, home, _usage = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    assert _latest_seq(state_root) == 2
    _db_exec(state_root,
             "UPDATE sqlite_sequence SET seq=99 WHERE name='generations'")
    _assert_refuses_everywhere(state_root, home,
                               sync_message="deleted")

    state_root, home = tmp_path / "text" / "state", tmp_path / "text" / "home"
    home.mkdir(parents=True)
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    _db_exec(state_root,
             "UPDATE sqlite_sequence SET seq='xx' WHERE name='generations'")
    _assert_refuses_everywhere(state_root, home,
                               sync_message="not an integer")


# ── pin: v8 Fix 5 — invalid_reason type-checked before digest ─────────────

def test_blob_invalid_reason_refuses_cleanly(tmp_path: Path):
    # A BLOB invalid_reason on an invalid row (digests then mismatch
    # anyway — deliberately NOT re-signed) refuses rc 2 on every
    # surface: no Traceback, and the refusal names invalid_reason.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    (usage_dir / "openai.json").write_text("{not json", encoding="utf-8")
    seed = _sync(state_root, home, tmp_path / "nosessions")
    assert seed.returncode == 0, (seed.stdout, seed.stderr)
    record = _read_bundle(state_root, 1)["files"]["openai.json"]
    assert record["state"] == "invalid"
    _db_exec(state_root,
             "UPDATE generation_files SET invalid_reason = "
             "CAST(x'00ff' AS BLOB) "
             "WHERE seq=1 AND kind='pool' AND name='openai.json'")
    view = _generation(state_root, home, "--json")
    assert view.returncode == 2, view.stdout
    assert "Traceback" not in view.stderr, view.stderr
    assert "invalid_reason" in view.stderr, view.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    assert "Traceback" not in listing.stderr, listing.stderr
    assert "invalid_reason" in listing.stderr, listing.stderr
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "Traceback" not in blocked.stderr, blocked.stderr
    assert "invalid_reason" in blocked.stderr, blocked.stderr


def test_canonical_rejects_non_json_cleanly():
    # The canonicalizer raises GenerationError (never TypeError) on
    # non-JSON values such as bytes read back from a tampered row.
    with pytest.raises(gen.GenerationError):
        gen._canonical({"a": b"\x00\xff"})
    with pytest.raises(gen.GenerationError):
        gen.record_digest_of({"stream_id": "s", "x": b"\x00"})


# ── pin: v9 B1 — positivity before conversion ─────────────────────────────

def test_negative_huge_stale_after_hours_refuses_cleanly(tmp_path: Path):
    # -(10**400) refuses EXACTLY like -1 does (int comparison is
    # exact at any magnitude — no float conversion happens first): a
    # clean pool-map refusal, no traceback, nothing committed. Both
    # the map default and a per-pool entry are pinned.
    huge_neg = -(10 ** 400)
    for scope in ("map", "pool"):
        state_root = tmp_path / scope / "state"
        home = tmp_path / scope / "home"
        home.mkdir(parents=True)
        usage_dir = state_root / "usage"
        read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        _write_openai(usage_dir, read_at, resets)

        def mutate(mapping, _scope=scope, _huge=huge_neg):
            if _scope == "map":
                for pool in mapping["pools"]:
                    pool.pop("stale_after_hours", None)
                mapping["stale_after_hours"] = _huge
            else:
                pool = next(p for p in mapping["pools"]
                            if "openai.json" in (p.get("files") or []))
                pool["stale_after_hours"] = _huge

        _write_pool_override(usage_dir, mutate)
        proc = _sync(state_root, home, tmp_path / "nosessions",
                     as_json=True)
        assert proc.returncode == 1, (scope, proc.stdout, proc.stderr)
        assert "pool map unreadable" in proc.stderr, (scope, proc.stderr)
        assert "Traceback" not in proc.stdout + proc.stderr, scope
        assert not _db_path(state_root).exists(), scope

    # The float-overflow spelling (-1e400, a JSON float that parses to
    # -inf) in a genuine pool-map file refuses with the same clean
    # shape — never a traceback.
    state_root = tmp_path / "strio" / "state"
    home = tmp_path / "strio" / "home"
    home.mkdir(parents=True)
    usage_dir = state_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)

    def mutate_str(mapping):
        for pool in mapping["pools"]:
            pool.pop("stale_after_hours", None)
        mapping["stale_after_hours"] = -123456789

    _write_pool_override(usage_dir, mutate_str)
    override = usage_dir / ".pools.local.json"
    override.write_text(override.read_text(encoding="utf-8").replace(
        "-123456789", "-1e400"), encoding="utf-8")
    proc = _sync(state_root, home, tmp_path / "nosessions", as_json=True)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "pool map unreadable" in proc.stderr, proc.stderr
    assert "Traceback" not in proc.stdout + proc.stderr
    assert not _db_path(state_root).exists()


# ── pin: v9 B2 — bootstrap admission is a closed set ───────────────────────

def _write_schema_only(state_root: Path, meta_rows) -> Path:
    """A schema-only DB: meta table only, no generations evidence."""
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(_db_connect(state_root)) as conn:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                     "value TEXT NOT NULL)")
        conn.executemany("INSERT INTO meta(key, value) VALUES (?,?)",
                         meta_rows)
        conn.commit()
    return usage_dir


def test_bootstrap_closed_set_refuses(tmp_path: Path):
    # Minting seq 1 requires meta schema_version ABSENT or exactly the
    # supported version, and no stream_id key of ANY kind: a wrong
    # version (999, or a non-string), an empty stream_id, or a BLOB
    # stream_id — all with zero rows — is NOT unborn: sync/view/list
    # refuse rc 2 and no seq 1 is ever minted over it.
    cases = {
        "bad-version": [("schema_version", "999")],
        "blob-version": [("schema_version", b"junk")],
        "empty-stream": [("schema_version", "4"), ("stream_id", "")],
        "blob-stream": [("schema_version", "4"), ("stream_id", b"\x00")],
        "stream-no-version": [("stream_id", "abc")],
    }
    for name, meta_rows in cases.items():
        state_root = tmp_path / name / "state"
        home = tmp_path / name / "home"
        home.mkdir(parents=True)
        read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        usage_dir = _write_schema_only(state_root, meta_rows)
        _write_openai(usage_dir, read_at, resets)
        view = _generation(state_root, home)
        assert view.returncode == 2, (name, view.stdout)
        assert "Traceback" not in view.stderr, (name, view.stderr)
        assert _generation(state_root, home, "--list").returncode == 2
        blocked = _sync(state_root, home, tmp_path / "nosessions",
                        as_json=True)
        assert blocked.returncode == 2, (name, blocked.stdout,
                                         blocked.stderr)
        assert "Traceback" not in blocked.stderr, (name, blocked.stderr)
        assert not GEN_LINE.search(blocked.stdout), (name, blocked.stdout)
        assert _zero_generations(state_root), name


# ── pin: v9 B3 — unknown probe runs barriers, writer decides ──────────────

def _in_process_sync_flaky_reader(state_root: Path, monkeypatch, capsys,
                                  fail_calls, fail_fsync=None,
                                  record=None):
    """_run_sync with a transient _connect_reader failure.

    fail_calls is the set of 1-based _connect_reader call numbers that
    raise (the sync gate consumes call 1; the zero-committed probe
    consumes call 2). fail_fsync/record behave like _in_process_sync.
    """
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import muse as muse_reader
    monkeypatch.undo()
    monkeypatch.delenv("MESH_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(state_root.parent / "home"))
    monkeypatch.setattr(muse_reader, "refresh",
                        lambda directory: "Muse skipped (binary not found)")
    real_reader = gen._connect_reader
    calls = {"n": 0}

    def flaky(path):
        calls["n"] += 1
        if calls["n"] in fail_calls:
            raise gen.GenerationError("injected transient reader failure")
        return real_reader(path)

    monkeypatch.setattr(gen, "_connect_reader", flaky)
    if fail_fsync is not None:
        monkeypatch.setattr(gen, "_fsync_dir", fail_fsync)
    if record is not None:
        real_fsync = gen._fsync_dir
        real_insert = gen._insert_generation_row

        def spy_fsync(path):
            record.append(str(path))
            return real_fsync(path)

        def spy_insert(conn, **kwargs):
            record.append("INSERT generation")
            return real_insert(conn, **kwargs)

        monkeypatch.setattr(gen, "_fsync_dir", spy_fsync)
        monkeypatch.setattr(gen, "_insert_generation_row", spy_insert)
    parser = _build_parser()
    args = parser.parse_args(
        ["sync", "--codex-sessions", str(state_root.parent / "nosessions"),
         "--as", "testcell", "--state-root", str(state_root), "--json"])
    return _run_sync(args), capsys.readouterr(), record


def test_unknown_probe_runs_full_barriers_then_writer_verdict(
        tmp_path: Path, monkeypatch, capsys):
    # v9 B3: a transient probe failure (the _zero_committed probe's
    # connect raises once) makes the store state UNKNOWN — the FULL
    # barrier set runs exactly like proven-zero, and the writer
    # transaction then decides. With an injected barrier EIO the sync
    # is rc 1 with no generation (NOT rc 0 with a generation); without
    # the EIO the barriers are traced and the sync proceeds to seq 1.
    state_root = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_schema_only(
        state_root, [("schema_version", "4")])
    _write_openai(usage_dir, read_at, resets)

    def always_fail(path):
        raise OSError("injected barrier EIO on unknown store")

    rc, captured, _record = _in_process_sync_flaky_reader(
        state_root, monkeypatch, capsys, {2}, fail_fsync=always_fail)
    assert rc == 1, (captured.out, captured.err)
    assert "Traceback" not in captured.err, captured.err
    assert _zero_generations(state_root)

    trace: list = []
    rc, captured, _record = _in_process_sync_flaky_reader(
        state_root, monkeypatch, capsys, {2}, record=trace)
    assert rc == 0, (captured.out, captured.err)
    assert _latest_seq(state_root) == 1
    # UNKNOWN ran the full chain — before the generation INSERT.
    assert trace.index(str(usage_dir)) < trace.index(
        "INSERT generation"), trace
    assert trace.index(str(state_root)) < trace.index(
        "INSERT generation"), trace



# ── pin: v10 — supported restore is dropped ───────────────────────────────

def test_retired_restore_flags_error_with_no_state_change(tmp_path: Path):
    # Passing either retired flag is an argparse-level error
    # (unknown argument, rc 2) with ZERO effects — the state tree is
    # byte-identical before and after.
    state_root, home, _usage = _seeded_state(tmp_path)
    before = _tree_snapshot(state_root)
    for flag in ("--restore-mark", "--restore-rotate"):
        proc = _cli("generation", flag, state_root=state_root, home=home)
        assert proc.returncode == 2, (flag, proc.stdout, proc.stderr)
        assert "unrecognized arguments" in proc.stderr, (flag, proc.stderr)
        assert _tree_snapshot(state_root) == before, flag


def test_mixed_era_row_refuses_everywhere(tmp_path: Path):
    # ONE immutable stream per root: a row whose generation_id binds
    # a foreign stream (digests re-signed around it) refuses rc 2 on
    # every surface — damaged history is NEVER converted to seq 1.
    state_root, home, _usage = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    assert _latest_seq(state_root) == 2
    foreign = "0" * 32 + ":2"

    def to_foreign(bundle):
        bundle["generation_id"] = foreign
        return bundle

    _db_resign(state_root, 2, to_foreign)
    _db_exec(state_root,
             "UPDATE generations SET generation_id=? WHERE seq=2",
             (foreign,))
    _assert_refuses_everywhere(state_root, home,
                               sync_message="does not match")


def test_established_rotation_key_refuses_everywhere(tmp_path: Path):
    # A meta carrying a rotation key refuses rc 2 everywhere — even on
    # an otherwise valid established store: rotation metadata is
    # inconsistent/unsupported, never silently honoured.
    state_root, home, _usage = _seeded_state(tmp_path)
    stream = _stream_id(state_root)
    _db_exec(state_root,
             "INSERT INTO meta(key, value) VALUES "
             "('current_stream_id', ?)", (stream,))
    _assert_refuses_everywhere(state_root, home,
                               sync_message="unknown keys")


def test_extra_stream_column_refuses_as_unsupported_shape(tmp_path: Path):
    # The retired per-row stream column is gone from the DDL: a stored
    # DB carrying it refuses as an unsupported schema shape — even
    # with uniform values on every row.
    state_root, home, _usage = _seeded_state(tmp_path)
    stream = _stream_id(state_root)
    with contextlib.closing(_db_connect(state_root)) as conn:
        conn.execute("ALTER TABLE generations ADD COLUMN stream_id TEXT")
        conn.execute("UPDATE generations SET stream_id=?", (stream,))
        conn.commit()
    _assert_refuses_everywhere(state_root, home,
                               sync_message="unsupported shape")


def test_restore_leftover_marker_refuses_until_manually_removed(
        tmp_path: Path):
    # A generations.restore-pending file left from the removed
    # restore procedure refuses sync/view/list/--seq rc 2 NAMING it as
    # a leftover (never "restore pending", never implicitly deleted):
    # after the operator removes it manually, the SAME store admits
    # normally.
    state_root, home, _usage = _seeded_state(tmp_path)
    # The literal on-disk name from the removed procedure, NOT the
    # module constant: a real leftover was written by the old binary,
    # so the constant's value itself is part of the contract.
    assert gen.RESTORE_MARKER == "generations.restore-pending"
    marker = state_root / "usage" / "generations.restore-pending"
    marker.write_text("leftover from the removed restore procedure\n",
                      encoding="utf-8")
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "leftover" in view.stderr, view.stderr
    assert gen.RESTORE_MARKER in view.stderr, view.stderr
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    assert "leftover" in listing.stderr, listing.stderr
    by_seq = _generation(state_root, home, "--seq", "1")
    assert by_seq.returncode == 2, by_seq.stdout
    assert "leftover" in by_seq.stderr, by_seq.stderr
    blocked = _sync(state_root, home, tmp_path / "nosessions",
                    as_json=True)
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert not GEN_LINE.search(blocked.stdout), blocked.stdout
    null_doc = json.loads(blocked.stdout.strip().splitlines()[-1])
    assert null_doc == {"generation_id": None,
                        "reason": "generation state corrupt"}, blocked.stdout
    assert "leftover" in blocked.stderr, blocked.stderr
    assert marker.is_file(), "the code never deletes the leftover"

    marker.unlink()
    assert _generation(state_root, home).returncode == 0
    assert _generation(state_root, home, "--list").returncode == 0
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert GEN_LINE.search(proc.stdout), proc.stdout


def test_fresh_root_recovery_mints_new_stream(tmp_path: Path):
    # The v10 recovery story: the old root stays untouched and
    # readable via its own root, while a sync on a DISTINCT genuinely
    # fresh root mints a new stream at seq 1 — the two roots coexist.
    old_root, old_home = tmp_path / "old" / "state", tmp_path / "old" / "home"
    old_home.mkdir(parents=True)
    old_usage = old_root / "usage"
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(old_usage, read_at, resets)
    first = _sync(old_root, old_home, tmp_path / "nosessions")
    assert first.returncode == 0, (first.stdout, first.stderr)
    old_id = GEN_LINE.search(first.stdout).group(1)

    new_root, new_home = tmp_path / "new" / "state", tmp_path / "new" / "home"
    new_home.mkdir(parents=True)
    new_usage = new_root / "usage"
    _write_openai(new_usage, read_at, resets)
    fresh = _sync(new_root, new_home, tmp_path / "nosessions")
    assert fresh.returncode == 0, (fresh.stdout, fresh.stderr)
    match = GEN_LINE.search(fresh.stdout)
    assert match and int(match.group(2)) == 1, fresh.stdout
    new_id = match.group(1)
    assert new_id.partition(":")[0] != old_id.partition(":")[0]

    # The old root's DB stays readable via its own root.
    view = _generation(old_root, old_home, "--seq", "1")
    assert view.returncode == 0, view.stderr
    assert old_id in view.stdout, (old_id, view.stdout)
    listing = _generation(new_root, new_home, "--list")
    assert listing.returncode == 0, listing.stderr
    assert [row["generation_id"]
            for row in json.loads(listing.stdout)["generations"]] == [new_id]


# ── pin: v13 — generated columns are a foreign shape (table_xinfo) ────

def _write_handled_empty_schema_generated_meta(state_root: Path, *,
                                               extra_def: str) -> Path:
    """The handled foreign shape plus one extra GENERATED meta column.

    Stock-minus-AUTOINCREMENT generations, stock generation_files,
    the bootstrap schema_version row, zero rows, no mark — but meta
    carries ``(key, value, extra GENERATED ...)``. PRAGMA table_info
    HIDES the generated column
    (the old read admitted this shape); table_xinfo exposes it with
    hidden 2 (VIRTUAL) or 3 (STORED) and the gate refuses rc 2 with
    zero effects.
    """
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(usage_dir / "generations.db"))
    try:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                     f"value TEXT NOT NULL, {extra_def})")
        conn.execute("INSERT INTO meta(key, value) VALUES "
                     "('schema_version', '4')")
        conn.execute(
            "CREATE TABLE generations(seq INTEGER PRIMARY KEY, "
            "generation_id TEXT NOT NULL UNIQUE, "
            "started_at TEXT NOT NULL, completed_at TEXT NOT NULL, "
            "content_digest TEXT NOT NULL, "
            "record_digest TEXT NOT NULL UNIQUE, "
            "prev_record_digest TEXT, pool_map_digest TEXT NOT NULL, "
            "pool_map_json TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE generation_files(seq INTEGER NOT NULL "
            "REFERENCES generations(seq), name TEXT NOT NULL, "
            "kind TEXT NOT NULL, state TEXT NOT NULL, sha256 TEXT, "
            "length INTEGER, content BLOB, invalid_reason TEXT, "
            "PRIMARY KEY(seq, kind, name))")
        conn.commit()
    finally:
        conn.close()
    return usage_dir


def test_empty_rebuild_meta_extra_virtual_generated_refuses_gate(
        tmp_path: Path):
    # v13(a): meta(key, value, extra GENERATED ALWAYS AS (...) VIRTUAL)
    # — table_info hides the extra column (the auditor's seq-1 variant),
    # so the gate must read table_xinfo and refuse rc 2 with zero
    # effects. View/list refuse too.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema_generated_meta(
        state_root,
        extra_def="extra TEXT GENERATED ALWAYS AS ('x') VIRTUAL")
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


def test_empty_rebuild_meta_extra_stored_generated_refuses_gate(
        tmp_path: Path):
    # v13(b): meta with an extra STORED NOT NULL generated column — the
    # variant that wrote both pool files and changed DB bytes before
    # refusing rc 1. The gate refuses rc 2 with zero effects.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema_generated_meta(
        state_root,
        extra_def="extra TEXT GENERATED ALWAYS AS ('x') STORED NOT NULL")
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


def test_empty_rebuild_generations_extra_virtual_generated_refuses_gate(
        tmp_path: Path):
    # v13(c): generations with an extra VIRTUAL generated column on an
    # otherwise handled proven-empty shape — hidden from table_info,
    # exposed by table_xinfo (hidden 2). The gate refuses rc 2 with
    # zero effects instead of entering the rebuild exemption.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema(state_root)
    with contextlib.closing(sqlite3.connect(str(usage_dir / "generations.db"))) as conn:
        conn.execute("ALTER TABLE generations ADD COLUMN extra TEXT "
                     "GENERATED ALWAYS AS ('x') VIRTUAL")
        conn.commit()
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="generations")


def test_empty_rebuild_generation_files_extra_stored_generated_refuses_gate(
        tmp_path: Path):
    # v13(d): generation_files with an extra STORED generated column
    # (NOT NULL, so a naive writer path would crash or write) — the
    # gate refuses rc 2 with zero effects.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_handled_empty_schema(state_root)
    with contextlib.closing(sqlite3.connect(str(usage_dir / "generations.db"))) as conn:
        conn.execute("ALTER TABLE generation_files ADD COLUMN extra TEXT "
                     "GENERATED ALWAYS AS ('x') STORED NOT NULL")
        conn.commit()
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="generation_files")


def test_empty_rebuild_exact_shape_control_still_normalizes(tmp_path: Path):
    # v13 control: exact-shape stores still admit — the handled
    # proven-empty shape (table_xinfo rows all hidden=0) normalizes to
    # seq 1, and a current-DDL empty store mints seq 1 too.
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    with contextlib.closing(sqlite3.connect(":memory:")) as probe:
        probe.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                      "value TEXT NOT NULL)")
        xinfo = probe.execute("PRAGMA table_xinfo(meta)").fetchall()
        assert xinfo and all(row[6] == 0 for row in xinfo)
    for name in ("handled", "current"):
        state_root = tmp_path / name / "state"
        home = tmp_path / name / "home"
        home.mkdir(parents=True)
        if name == "handled":
            usage_dir = _write_handled_empty_schema(state_root)
        else:
            usage_dir = _write_current_empty_schema(state_root)
        _write_openai(usage_dir, read_at, resets)
        proc = _sync(state_root, home, tmp_path / "nosessions")
        assert proc.returncode == 0, (name, proc.stdout, proc.stderr)
        match = GEN_LINE.search(proc.stdout)
        assert match and int(match.group(2)) == 1, (name, proc.stdout)
        assert _generation(state_root, home).returncode == 0


# ── pins v14/v15: closed-set exact schema admission (D1-D6, G1-G2) ───
# The reference-DB gate compares the on-disk schema against in-memory
# references built from the shipped DDL (current, the two
# without-AUTOINCREMENT twins, and partial bootstrap subsets) BEFORE
# any refresh, push, or commit effect. A retyped column, a CHECK
# clause, or an unknown extra index/trigger is invisible to the old
# column-name read but refuses here with zero effects.

def _write_meta_variant_schema(state_root: Path, meta_ddl: str, *,
                               generations_autoincrement: bool = True,
                               schema_version: "str | None" = "4"
                               ) -> Path:
    """An otherwise-exact store with a foreign meta table.

    Stock generations (with or without AUTOINCREMENT) and stock
    generation_files (with CHECKs), bootstrap-only meta, zero rows:
    only the meta DDL differs, so a refusal names meta.
    ``schema_version=None`` leaves meta empty (an INTEGER PRIMARY
    KEY cannot hold the text bootstrap key at all).
    """
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(usage_dir / "generations.db"))
    try:
        conn.execute(meta_ddl)
        if schema_version is not None:
            conn.execute("INSERT INTO meta(key, value) VALUES "
                         "('schema_version', ?)", (schema_version,))
        if generations_autoincrement:
            conn.executescript(gen._SCHEMA_TABLE_STMTS[1] + ";")
        else:
            conn.execute(gen._REFERENCE_GENERATIONS_NO_AI)
        conn.executescript(gen._SCHEMA_TABLE_STMTS[2] + ";")
        conn.commit()
    finally:
        conn.close()
    return usage_dir


def _assert_sync_tuple_reads_back(state_root: Path, home: Path,
                                  sessions: Path):
    """One rc0 sync reads back cleanly (v15 G2 global invariant).

    The emitted sync tuple and the view tuple agree on
    generation_id, seq, completed_at, and digest, and --list serves
    the same generation: rc 0 implies the just-committed generation
    verifies.
    """
    proc = _sync(state_root, home, sessions)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    match = GEN_LINE.search(proc.stdout)
    assert match, proc.stdout
    view = _generation(state_root, home)
    assert view.returncode == 0, view.stderr
    seen = GEN_VIEW.search(view.stdout)
    assert seen, view.stdout
    assert (seen.group(1), seen.group(2), seen.group(3),
            seen.group(4)) == (match.group(1), match.group(2),
                               match.group(3), match.group(4)), (
        proc.stdout, view.stdout)
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 0, listing.stderr
    assert match.group(1) in listing.stdout, listing.stdout
    return proc


@pytest.mark.parametrize("autoincrement", [True, False])
def test_meta_integer_primary_key_refuses_gate(tmp_path: Path,
                                              autoincrement: bool):
    # D1 (with AUTOINCREMENT) / D2 (without): meta(key INTEGER PRIMARY
    # KEY, value TEXT) — the names match but the declared type does
    # not. The without-AUTOINCREMENT half must NOT enter the
    # EMPTY-REBUILD exemption: the twin admits only our exact meta.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_meta_variant_schema(
        state_root,
        "CREATE TABLE meta(key INTEGER PRIMARY KEY, value TEXT NOT NULL)",
        generations_autoincrement=autoincrement,
        schema_version=None)
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


@pytest.mark.parametrize("autoincrement", [True, False])
def test_meta_check_constraint_refuses_gate(tmp_path: Path,
                                            autoincrement: bool):
    # D3 (with AUTOINCREMENT) / D4 (without): meta with a CHECK
    # clause — invisible to a column-name read, caught by the
    # normalized CREATE-text dimension of the reference comparison.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_meta_variant_schema(
        state_root,
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT, "
        "CHECK(value <> ''))",
        generations_autoincrement=autoincrement)
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


@pytest.mark.parametrize("autoincrement", [True, False])
def test_extra_trigger_refuses_gate(tmp_path: Path, autoincrement: bool):
    # D5: exact DDL everywhere PLUS one extra trigger on meta. A
    # trigger can fail an INSERT after effects exactly like a CHECK,
    # so the gate refuses it with zero effects. With AUTOINCREMENT
    # the store is established (a seeded seq 1); without, it is the
    # proven-empty handled twin carrying the trigger.
    if autoincrement:
        state_root, home, _usage = _seeded_state(tmp_path)
    else:
        state_root, home = tmp_path / "state", tmp_path / "home"
        home.mkdir()
        read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        usage_dir = _write_handled_empty_schema(state_root)
        _write_openai(usage_dir, read_at, resets)
    _db_exec(state_root,
             "CREATE TRIGGER meta_no_insert BEFORE INSERT ON meta "
             "BEGIN SELECT RAISE(ABORT, 'frozen'); END")
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


@pytest.mark.parametrize("autoincrement", [True, False])
def test_extra_index_refuses_gate(tmp_path: Path, autoincrement: bool):
    # D6: exact DDL everywhere PLUS one extra non-autoindex index on
    # generations (established with AUTOINCREMENT, proven-empty twin
    # without). Unknown indexes refuse at the gate with zero effects.
    if autoincrement:
        state_root, home, _usage = _seeded_state(tmp_path)
    else:
        state_root, home = tmp_path / "state", tmp_path / "home"
        home.mkdir()
        read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
        resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
        usage_dir = _write_handled_empty_schema(state_root)
        _write_openai(usage_dir, read_at, resets)
    _db_exec(state_root,
             "CREATE INDEX generations_extra_gid ON "
             "generations(generation_id)")
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="generations")


@pytest.mark.parametrize("autoincrement", [True, False])
def test_meta_length_check_refuses_gate(tmp_path: Path,
                                        autoincrement: bool):
    # G1: meta.value with CHECK(length(value) <= 8) — previously wrote
    # opencode.json, made 2 PUTs, then failed rc 1 at INSERT. Now the
    # gate refuses rc 2 with zero effects.
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    usage_dir = _write_meta_variant_schema(
        state_root,
        "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL "
        "CHECK(length(value) <= 8))",
        generations_autoincrement=autoincrement)
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="meta")


def test_meta_integer_value_false_success_now_refuses_gate(
        tmp_path: Path):
    # G2: meta.value INTEGER NOT NULL — previously a FALSE SUCCESS
    # (sync rc 0 storing schema_version as integer 4, then view rc 2).
    # Now the gate refuses rc 2 with zero effects, with and without
    # AUTOINCREMENT. The control first pins the global invariant
    # behind the case: every rc 0 sync in this test reads back cleanly
    # through the view with the exact generation tuple.
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    control_root = tmp_path / "control" / "state"
    control_home = tmp_path / "control" / "home"
    control_home.mkdir(parents=True)
    control_usage = _write_current_empty_schema(control_root)
    _write_openai(control_usage, read_at, resets)
    proc = _assert_sync_tuple_reads_back(
        control_root, control_home, tmp_path / "nosessions")
    match = GEN_LINE.search(proc.stdout)
    assert match and int(match.group(2)) == 1, proc.stdout
    for name, autoincrement in (("with-ai", True),
                                ("without-ai", False)):
        state_root = tmp_path / name / "state"
        home = tmp_path / name / "home"
        home.mkdir(parents=True)
        usage_dir = _write_meta_variant_schema(
            state_root,
            "CREATE TABLE meta(key TEXT PRIMARY KEY, "
            "value INTEGER NOT NULL)",
            generations_autoincrement=autoincrement)
        _write_openai(usage_dir, read_at, resets)
        _assert_gate_refusal_zero_effects(
            state_root, home, tmp_path / "nosessions",
            sync_message="meta")


def test_closed_set_controls_commit_and_read_back(tmp_path: Path):
    # Controls: the exact current DDL store commits seq 1 and the
    # handled EMPTY-REBUILD shape still normalizes to seq 1 — and both
    # read back cleanly through the view with the exact tuple.
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    for name, writer in (("current", _write_current_empty_schema),
                         ("handled", _write_handled_empty_schema)):
        state_root = tmp_path / name / "state"
        home = tmp_path / name / "home"
        home.mkdir(parents=True)
        usage_dir = writer(state_root)
        _write_openai(usage_dir, read_at, resets)
        proc = _assert_sync_tuple_reads_back(
            state_root, home, tmp_path / "nosessions")
        match = GEN_LINE.search(proc.stdout)
        assert match and int(match.group(2)) == 1, (name, proc.stdout)


# ── pin: round-9 F1 — the admission inventories the whole schema ──────────

def _write_partial_no_meta(state_root: Path) -> Path:
    """Proven-empty partial bootstrap without the meta table.

    Our generations + generations_files DDL (AUTOINCREMENT, so the
    sqlite_sequence table exists but holds no mark), zero rows: a
    crash-interrupted bootstrap that recovers on its own — unless a
    foreign object occupies a reserved name.
    """
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(
            str(usage_dir / "generations.db"))) as conn:
        conn.executescript(gen._SCHEMA_TABLE_STMTS[1] + ";\n"
                           + gen._SCHEMA_TABLE_STMTS[2] + ";")
        conn.commit()
    return usage_dir


def _write_partial_no_generation_files(state_root: Path) -> Path:
    """Proven-empty partial bootstrap without generation_files.

    Our meta + generations DDL, bootstrap-only meta, zero rows: the
    mirror crash-interrupted shape for the generation_files pins.
    """
    usage_dir = state_root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(
            str(usage_dir / "generations.db"))) as conn:
        conn.executescript(gen._SCHEMA_TABLE_STMTS[0] + ";\n"
                           + gen._SCHEMA_TABLE_STMTS[1] + ";")
        conn.execute("INSERT INTO meta(key, value) VALUES "
                     "('schema_version', '4')")
        conn.commit()
    return usage_dir


def _round9_state(tmp_path: Path, name: str):
    state_root = tmp_path / name / "state"
    home = tmp_path / name / "home"
    home.mkdir(parents=True)
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    return state_root, home, read_at, resets


def test_view_named_meta_refuses_gate(tmp_path: Path):
    # F1(a): CREATE VIEW meta AS SELECT ... on an otherwise
    # proven-empty bootstrap store refuses rc 2 at the gate with zero
    # effects (pool inputs make no difference to the pin).
    state_root, home, read_at, resets = _round9_state(tmp_path, "a")
    usage_dir = _write_partial_no_meta(state_root)
    with contextlib.closing(sqlite3.connect(
            str(usage_dir / "generations.db"))) as conn:
        conn.execute("CREATE VIEW meta AS SELECT 'schema_version' AS key,"
                     " '4' AS value")
        conn.commit()
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="foreign views")


@pytest.mark.parametrize("spelling", ["MeTa", "META"])
def test_view_case_variant_meta_refuses_gate(tmp_path: Path, spelling: str):
    # F1(b)(c): a view named MeTa / META (case-variant spellings of a
    # reserved name) refuses rc 2 at the gate with zero effects.
    state_root, home, read_at, resets = _round9_state(
        tmp_path, f"view-{spelling}")
    usage_dir = _write_partial_no_meta(state_root)
    with contextlib.closing(sqlite3.connect(
            str(usage_dir / "generations.db"))) as conn:
        conn.execute(f'CREATE VIEW "{spelling}" AS SELECT 1 AS x')
        conn.commit()
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="foreign views")


def test_view_named_generation_files_refuses_gate(tmp_path: Path):
    # F1(d): a view named generation_files on an otherwise
    # proven-empty bootstrap store refuses rc 2 with zero effects.
    state_root, home, read_at, resets = _round9_state(tmp_path, "d")
    usage_dir = _write_partial_no_generation_files(state_root)
    with contextlib.closing(sqlite3.connect(
            str(usage_dir / "generations.db"))) as conn:
        conn.execute("CREATE VIEW generation_files AS SELECT 1 AS seq")
        conn.commit()
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="foreign views")


def test_case_variant_table_meta_refuses_gate(tmp_path: Path):
    # F1(e): a table created as "META" (case-variant spelling, exact
    # our columns) refuses rc 2 at the gate with zero effects — our
    # DDL creates 'meta', and SQLite identifiers are
    # case-insensitive, so the variant spelling is foreign.
    state_root, home, read_at, resets = _round9_state(tmp_path, "e")
    usage_dir = _write_partial_no_meta(state_root)
    with contextlib.closing(sqlite3.connect(
            str(usage_dir / "generations.db"))) as conn:
        conn.execute('CREATE TABLE "META"(key TEXT PRIMARY KEY, '
                     'value TEXT NOT NULL)')
        conn.commit()
    _write_openai(usage_dir, read_at, resets)
    _assert_gate_refusal_zero_effects(
        state_root, home, tmp_path / "nosessions",
        sync_message="colliding")


def test_partial_bootstrap_meta_only_recovers_seq1(tmp_path: Path):
    # F1 control: a genuine partial bootstrap (only meta created by
    # our DDL, crashed before generations) still recovers and mints
    # seq 1 — nothing foreign occupies the names, so absence stays
    # provable and the unborn path recovers.
    state_root, home, read_at, resets = _round9_state(
        tmp_path, "control")
    usage_dir = state_root / "usage"
    _write_openai(usage_dir, read_at, resets)
    with contextlib.closing(sqlite3.connect(
            str(usage_dir / "generations.db"))) as conn:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, "
                     "value TEXT NOT NULL)")
        conn.commit()
    proc = _sync(state_root, home, tmp_path / "nosessions")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    match = GEN_LINE.search(proc.stdout)
    assert match and int(match.group(2)) == 1, proc.stdout
    assert _generation(state_root, home).returncode == 0
