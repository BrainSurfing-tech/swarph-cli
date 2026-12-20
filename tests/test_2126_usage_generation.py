"""Card #2126 — `swarph usage sync` commits an atomic generation record.

Drives the REAL CLI (`python -m swarph_cli usage ... --state-root <tmp>`
via subprocess) for every pin: bundle+pointer commit under the usage
state dir, serialized+durable protocol, strictly read-only
`swarph usage generation` view. A fake Codex sessions dir (a rollout
with a rate_limits event), a fake opencode timer file, SWARPH_USAGE_NOW
fake clock, and a tiny local HTTP stub for the roster push. The roster
is unconfigured (disabled) by default; HOME points at an empty dir so
the real `muse` binary is never found and the real ~/.codex is never
read.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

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


def _hand_digest(bundle: dict) -> str:
    """Recompute the bundle digest exactly per the module docstring."""
    names = sorted(bundle["files"])
    parts = []
    for name in names:
        entry = bundle["files"][name]
        if entry.get("absent") is True:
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


def _read_bundle(state_root: Path, seq: int) -> dict:
    path = (state_root / "usage" / "generations"
            / f"gen-{seq:020d}.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _read_manifest(state_root: Path) -> dict:
    return json.loads(
        (state_root / "usage" / "generation.json").read_text(
            encoding="utf-8"))


def _latest_seq(state_root: Path) -> int:
    return _read_manifest(state_root)["entries"][-1]["seq"]


def _read_log_lines(state_root: Path) -> list:
    path = state_root / "usage" / "generations" / "committed.log"
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line]


# ── pin 1: success commits; view rows match show rows ────────────────────

def test_success_commits_pointer_bundle_and_view_matches_show(
        tmp_path: Path):
    """Codex-rollout sync commits seq 1; digest verifies by hand-recompute.

    The stdout generation tuple matches the manifest entry+bundle on
    disk, and the generation view rows match `show --json` rows for the
    same inputs (read_at pinned 2h back so the seconds between the two
    reads cannot cross a rounding boundary).

    (Adapted for the history manifest: generation.json is now the
    manifest, not the pointer; the bundle carries content_digest,
    record_digest and the prev_record_digest chain.)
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

    manifest = _read_manifest(state_root)
    bundle = _read_bundle(state_root, 1)
    assert manifest["schema_version"] == 2
    assert len(manifest["entries"]) == 1
    entry = manifest["entries"][0]
    assert entry["generation_id"] == generation_id == bundle["generation_id"]
    assert entry["seq"] == seq == bundle["seq"] == 1
    assert entry["completed_at"] == completed_at == bundle["completed_at"]
    assert entry["content_digest"] == digest == bundle["content_digest"]
    assert entry["record_digest"] == bundle["record_digest"]
    assert entry["bundle"] == "generations/gen-00000000000000000001.json"
    assert bundle["prev_record_digest"] is None
    assert bundle["schema_version"] == 2
    assert bundle["inputs"] == {"xai-key-map.json": {"absent": True}}
    assert _hand_digest(bundle) == digest
    assert [line["seq"] for line in _read_log_lines(state_root)] == [1]
    assert _read_log_lines(state_root)[0]["record_digest"] == (
        bundle["record_digest"])

    view = _generation(state_root, home, "--json")
    assert view.returncode == 0, view.stderr
    view_doc = json.loads(view.stdout)
    show = _show(state_root, home, sessions, "--json",
                 opencode_file=timer)
    assert show.returncode == 0, show.stderr
    show_doc = json.loads(show.stdout)
    assert view_doc["generation"]["generation_id"] == generation_id
    assert view_doc["rows"] == show_doc["rows"]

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
    manifest = _read_manifest(state_root)
    entry = manifest["entries"][0]
    assert doc["generation_id"] == entry["generation_id"]
    assert doc["seq"] == entry["seq"] == 1
    assert doc["completed_at"] == entry["completed_at"]
    assert doc["digest"] == entry["content_digest"]
    assert doc["record_digest"] == entry["record_digest"]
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
    assert not (usage_dir / "generations").exists()
    assert not (usage_dir / "generation.json").exists()
    assert not (usage_dir / ".sync.lock").exists()

    # Historic behaviour: an unreadable pool map fails even a dry-run.
    (usage_dir / ".pools.local.json").write_text("{nope", encoding="utf-8")
    bad = _sync(state_root, home, tmp_path / "nosessions", dry_run=True,
                as_json=True)
    assert bad.returncode == 1, bad.stderr
    assert "pool map unreadable" in bad.stderr
    assert json.loads(bad.stdout.strip().splitlines()[-1]) == {
        "generation_id": None, "reason": "pool map unreadable"}
    assert not (usage_dir / "generation.json").exists()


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

    assert sorted(p.name for p in (usage_dir / "generations").iterdir()
                  if p.name.startswith("gen-")) == [
        "gen-00000000000000000001.json"]
    assert _latest_seq(state_root) == 1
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
    assert _hand_digest(_read_bundle(state_root, 1))
    assert _hand_digest(_read_bundle(state_root, 2))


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


# ── pin 8: clock rollback refuses ─────────────────────────────────────────

def test_clock_rollback_refuses_commit(tmp_path: Path):
    # Adapted: the rollback is small (60s, inside the 5min future skew)
    # so the previous generation still validates and the commit's own
    # clock-regression check fires. A large rollback now refuses earlier
    # as future evidence (see test_big_rollback_refuses_as_future).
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
    assert "regression" in rolled.stderr.lower(), rolled.stderr
    assert not GEN_LINE.search(rolled.stdout), rolled.stdout
    assert sorted(p.name for p in (usage_dir / "generations").iterdir()
                  if p.name.startswith("gen-")) == [
        "gen-00000000000000000001.json"]
    assert _latest_seq(state_root) == 1


def test_big_rollback_refuses_as_future(tmp_path: Path):
    # A rollback beyond the skew window refuses at the check_syncable
    # gate: the previous generation's completed_at is in the reader's
    # future, and future evidence is never admitted.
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


# ── pin 9d: --list flags a corrupt older bundle; --id reads by id ──────

def test_list_reports_invalid_bundle_and_id_reads_older(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    first_id = _read_bundle(state_root, 1)["generation_id"]

    bundle_path = usage_dir / "generations" / "gen-00000000000000000001.json"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    last = bundle["content_digest"][-1]
    bundle["content_digest"] = (
        bundle["content_digest"][:-1] + ("0" if last != "0" else "1"))
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n",
                           encoding="utf-8")

    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    doc = json.loads(listing.stdout)
    assert [e["seq"] for e in doc["generations"]] == [2]
    assert [i["seq"] for i in doc["invalid"]] == [1]
    assert doc["gaps"] == []

    # The pointer still names seq 2, so the default view is unaffected.
    view = _generation(state_root, home)
    assert view.returncode == 0, view.stderr

    by_id = _generation(state_root, home, "--id", first_id)
    assert by_id.returncode == 2, by_id.stdout
    assert "digest" in by_id.stderr.lower()


# ── pin 9: corrupt pointer / bundle; extra file excluded ─────────────────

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


def test_corrupt_pointer_refuses_view_and_next_sync(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)

    (usage_dir / "generation.json").write_text("{", encoding="utf-8")
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "generation" in view.stderr.lower()

    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 2, (nxt.stdout, nxt.stderr)
    assert "refusing to reset" in nxt.stderr
    assert not GEN_LINE.search(nxt.stdout), nxt.stdout
    assert (usage_dir / "generation.json"
            ).read_text(encoding="utf-8") == "{"
    assert sorted(p.name for p in (usage_dir / "generations").iterdir()
                  if p.name.startswith("gen-")) == [
        "gen-00000000000000000001.json"]


def test_corrupt_bundle_byte_fails_view_with_digest_mismatch(
        tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)

    bundle_path = usage_dir / "generations" / "gen-00000000000000000001.json"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    # Corrupt the recorded content digest itself: every file entry still
    # proves against its own sha256, so only the bundle-level digest
    # check can catch this.
    last = bundle["content_digest"][-1]
    bundle["content_digest"] = (
        bundle["content_digest"][:-1] + ("0" if last != "0" else "1"))
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n",
                           encoding="utf-8")

    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "digest" in view.stderr.lower(), view.stderr
    assert view.stdout == ""


def test_extra_unlisted_file_excluded_from_next_bundle(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    old_digest = _read_bundle(state_root, 1)["content_digest"]

    (usage_dir / "extra.json").write_text('{"hello": 1}', encoding="utf-8")
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    bundle = _read_bundle(state_root, 2)
    assert "extra.json" not in bundle["files"]
    assert set(bundle["files"]) == {
        "claude.json", "google.json", "muse.json", "grok.json",
        "xai.json", "openai.json", "opencode.json"}
    assert bundle["content_digest"] == old_digest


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

def test_generation_reads_change_no_state_bytes(tmp_path: Path):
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
    for argv in ((), ("--list",), ("--json",), ("--seq", "1")):
        proc = _generation(state_root, home, *argv)
        assert proc.returncode == 0, (argv, proc.stderr)
    assert _tree_snapshot(usage_dir) == before_files
    assert (usage_dir / "opencode.json").read_bytes() == before_opencode
    assert (usage_dir / "opencode.json").stat().st_mtime_ns == before_mtime

    # The setup really is one where show would refresh opencode ...
    show = _show(state_root, home, tmp_path / "nosessions",
                 opencode_file=timer)
    assert show.returncode == 0, show.stderr
    assert (usage_dir / "opencode.json").read_bytes() != before_opencode


# ── pin 12: concurrent show during syncs — always one whole generation ──

def test_concurrent_show_during_syncs_always_whole(tmp_path: Path):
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
            # is self-consistent and its digest verifies. The live
            # pointer may already have moved past it; it must never
            # regress behind it.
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


# ── pin 13: orphan bundle NEVER served, never reused ───────────────────
#
# Rewritten for the history manifest (deliberate change): an unlisted
# bundle file is an orphan — invisible to --seq/--id/--list even after
# a later successful sync, and its seq is never reused. The old
# pointer-rollback semantics (orphan readable after rollback) are gone:
# a rollback now refuses via the manifest/log cross-check instead.

def _hand_orphan(state_root: Path, seq: int) -> dict:
    """Craft a valid but UNLISTED bundle file (orphan) for seq.

    Copied from seq 1, re-sequenced and re-chained, written with no log
    or manifest update.
    """
    first = _read_bundle(state_root, 1)
    orphan = dict(first)
    stream = first["stream_id"]
    orphan["seq"] = seq
    orphan["generation_id"] = f"{stream}:{seq}"
    orphan["prev_record_digest"] = first["record_digest"]
    rest = {k: v for k, v in orphan.items() if k != "record_digest"}
    orphan["record_digest"] = hashlib.sha256(json.dumps(
        rest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return orphan


def test_orphan_bundle_skipped_by_next_seq(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    stream = _read_bundle(state_root, 1)["stream_id"]

    orphan = _hand_orphan(state_root, 2)
    (usage_dir / "generations" / "gen-00000000000000000002.json"
     ).write_text(json.dumps(orphan, indent=2) + "\n", encoding="utf-8")

    # Orphan-after-no-later-success is invisible everywhere ...
    assert _generation(state_root, home, "--seq", "2").returncode == 2
    assert "no committed generation with seq 2" in _generation(
        state_root, home, "--seq", "2").stderr
    assert _generation(
        state_root, home, "--id", f"{stream}:2").returncode == 2
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 0, listing.stdout
    doc = json.loads(listing.stdout)
    assert [e["seq"] for e in doc["generations"]] == [1]
    assert doc["uncommitted_bundles"] == 1

    # ... and stays invisible after a later successful sync, whose seq
    # allocation counts the orphan filename (never reused).
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    match = GEN_LINE.search(nxt.stdout)
    assert match and int(match.group(2)) == 3, nxt.stdout
    assert _latest_seq(state_root) == 3
    third = _read_bundle(state_root, 3)
    assert third["prev_record_digest"] == _read_bundle(
        state_root, 1)["record_digest"]
    assert _generation(state_root, home, "--seq", "2").returncode == 2
    # The later sync jumped the orphan seq, so the committed history has
    # a literal 1..latest hole: --list flags gaps [2] (rc 2) while still
    # never serving the orphan. Sync and the default view are unaffected.
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    doc = json.loads(listing.stdout)
    assert [e["seq"] for e in doc["generations"]] == [1, 3]
    assert doc["gaps"] == [2]
    assert doc["uncommitted_bundles"] == 1
    assert [i["seq"] for i in doc["invalid"]] == []
    assert _generation(state_root, home).returncode == 0
    nxt2 = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt2.returncode == 0, nxt2.stderr
    assert _latest_seq(state_root) == 4


# ── pin: swapped intact bundles, tail gap, rollback ─────────────────────

def _resign(bundle: dict) -> dict:
    """Recompute the record digest after hand-editing a test bundle."""
    bundle = dict(bundle)
    rest = {k: v for k, v in bundle.items() if k != "record_digest"}
    bundle["record_digest"] = hashlib.sha256(json.dumps(
        rest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return bundle


def test_swapped_intact_bundles_rejected(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    first = usage_dir / "generations" / "gen-00000000000000000001.json"
    second = usage_dir / "generations" / "gen-00000000000000000002.json"
    first.write_bytes(second.read_bytes())  # intact bundle 2 at slot 1

    by_seq = _generation(state_root, home, "--seq", "1")
    assert by_seq.returncode == 2, by_seq.stdout
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    doc = json.loads(listing.stdout)
    assert [e["seq"] for e in doc["generations"]] == [2]
    assert [i["seq"] for i in doc["invalid"]] == [1]


def test_tail_gap_invalid_everywhere_and_blocks_sync(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    (usage_dir / "generations"
     / "gen-00000000000000000002.json").unlink()

    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    doc = json.loads(listing.stdout)
    assert [i["seq"] for i in doc["invalid"]] == [2]
    assert [e["seq"] for e in doc["generations"]] == [1]

    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "refusing to reset" in blocked.stderr
    assert not GEN_LINE.search(blocked.stdout), blocked.stdout
    assert sorted(p.name for p in (usage_dir / "generations").iterdir()
                  if p.name.startswith("gen-")) == [
        "gen-00000000000000000001.json"]
    assert _latest_seq(state_root) == 2


def test_manifest_rollback_refuses_everywhere(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    manifest_at_1 = (usage_dir / "generation.json").read_bytes()
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    assert _latest_seq(state_root) == 2
    (usage_dir / "generation.json").write_bytes(manifest_at_1)

    for argv in ((), ("--list",), ("--seq", "2")):
        proc = _generation(state_root, home, *argv)
        assert proc.returncode == 2, (argv, proc.stdout)
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "mismatch" in blocked.stderr
    assert not GEN_LINE.search(blocked.stdout), blocked.stdout

    # Restoring the manifest with bundle 2 ALSO deleted still refuses:
    # no seq is ever reused over a log/manifest mismatch.
    (usage_dir / "generations"
     / "gen-00000000000000000002.json").unlink()
    assert _generation(state_root, home, "--seq", "2").returncode == 2
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert sorted(p.name for p in (usage_dir / "generations").iterdir()
                  if p.name.startswith("gen-")) == [
        "gen-00000000000000000001.json"]


def test_unreadable_committed_log_refuses_everywhere(tmp_path: Path):
    # F3: an unreadable committed.log is corrupt state (rc 2 everywhere),
    # never an empty history with rc 0.
    state_root, home, usage_dir = _seeded_state(tmp_path)
    log_path = usage_dir / "generations" / "committed.log"
    log_path.unlink()
    log_path.mkdir()
    for argv in ((), ("--list",), ("--seq", "1")):
        proc = _generation(state_root, home, *argv)
        assert proc.returncode == 2, (argv, proc.stdout)
        assert "Traceback" not in proc.stderr, proc.stderr
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert not GEN_LINE.search(blocked.stdout), blocked.stdout

    # Fresh state (no manifest at all): the same unreadable log must refuse
    # BEFORE any sync effect — a mutant that reads it as [] sees "fresh
    # state" and runs the refresh (here: would write opencode.json).
    state2, home2 = tmp_path / "state2", tmp_path / "home2"
    home2.mkdir()
    usage2 = state2 / "usage"
    (usage2 / "generations" / "committed.log").mkdir(parents=True)
    read_at = _iso(datetime.now(timezone.utc) - timedelta(minutes=30))
    resets = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    _write_openai(usage2, read_at, resets)
    timer = tmp_path / "timer2.json"
    _write_timer(timer, read_at, resets)
    blocked2 = _sync(state2, home2, tmp_path / "nosessions",
                     opencode_file=timer)
    assert blocked2.returncode == 2, (blocked2.stdout, blocked2.stderr)
    assert "committed.log" in blocked2.stderr, blocked2.stderr
    assert not (usage2 / "opencode.json").exists(), blocked2.stdout
    assert not (usage2 / "generation.json").exists(), blocked2.stdout


def _resign_state(state_root: Path, transform) -> None:
    """Apply transform(bundle) and re-sign bundle + manifest + log."""
    usage_dir = state_root / "usage"
    bundle_path = (usage_dir / "generations"
                   / "gen-00000000000000000001.json")
    bundle = transform(json.loads(bundle_path.read_text(encoding="utf-8")))
    bundle = _resign(bundle)
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n",
                           encoding="utf-8")
    manifest_path = usage_dir / "generation.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["entries"][0]
    entry.update({key: bundle[key] for key in (
        "started_at", "completed_at", "content_digest", "record_digest")})
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n",
                             encoding="utf-8")
    log_path = usage_dir / "generations" / "committed.log"
    log_path.write_text(json.dumps(
        {"seq": 1, "generation_id": bundle["generation_id"],
         "record_digest": bundle["record_digest"]},
        sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")


def test_started_after_completed_rejected(tmp_path: Path):
    state_root, home, _usage = _seeded_state(tmp_path)

    def swap(bundle):
        bundle["started_at"], bundle["completed_at"] = (
            bundle["completed_at"], bundle["started_at"])
        return bundle

    _resign_state(state_root, swap)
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
    assert _read_bundle(state_root, 1)["completed_at"].startswith("2099-")

    # Real-clock reads reject the future evidence everywhere.
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "future" in view.stderr
    assert _generation(state_root, home, "--seq", "1").returncode == 2
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout


def test_bad_utf8_manifest_is_clean_rc2(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    (usage_dir / "generation.json").write_bytes(b"\xff\xfe{\x00bad")
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "Traceback" not in view.stderr
    assert "UTF-8" in view.stderr
    # --list reports the invalidity inside its payload (still rc 2).
    listing = _generation(state_root, home, "--list")
    assert listing.returncode == 2, listing.stdout
    assert "Traceback" not in listing.stderr
    doc = json.loads(listing.stdout)
    assert doc["generations"] == []
    assert [i["path"] for i in doc["invalid"]] == ["generation.json"]
    assert "UTF-8" in doc["invalid"][0]["error"]
    blocked = _sync(state_root, home, tmp_path / "nosessions")
    assert blocked.returncode == 2, (blocked.stdout, blocked.stderr)
    assert "Traceback" not in blocked.stderr


# ── pin 14: missing pool file recorded absent ────────────────────────────

def test_missing_pool_file_recorded_absent(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    bundle = _read_bundle(state_root, 1)
    assert bundle["files"]["claude.json"] == {"absent": True}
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
        '"resets_at": "' + resets + '"}}}',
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
    assert "invalid" in record and "duplicate key" in record["invalid"]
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
    assert "invalid" in _read_bundle(state_root, 1)["files"]["openai.json"]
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
    assert bundle["files"]["alt.json"]["sha256"]
    assert bundle["files"]["openai.json"] == {"absent": True}
    rows = _view_rows(state_root, home)
    assert rows["OpenAI"]["status"] == "ok"
    assert rows["OpenAI"]["used_pct"] == 33.0
    assert rows["OpenAI"]["source"] == "test"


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
    assert len(_read_log_lines(state_root)) == 1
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


# ── pin: fsync order recorder + fault injection ─────────────────────────

def _patched_commit_setup(tmp_path, monkeypatch):
    """Fresh staged state + a recording wrapper around the real helpers."""
    from swarph_cli.usage import generation as gen
    from swarph_cli.usage import load_pool_map
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    pool_map = load_pool_map(None)
    staged = gen.stage_inputs(usage_dir, pool_map)
    calls: list = []
    real = (gen._mkdir_all, gen._fsync_dir, gen._fsync_file,
            gen._os_replace)
    def mkdir(path):
        calls.append(("mkdir", str(path)))
        return real[0](path)
    def fsync_dir(path):
        calls.append(("fsync_dir", str(path)))
        return real[1](path)
    def fsync_file(fileno):
        calls.append(("fsync_file",))
        return real[2](fileno)
    def replace(src, dst):
        calls.append(("replace",))
        return real[3](src, dst)
    monkeypatch.setattr(gen, "_mkdir_all", mkdir)
    monkeypatch.setattr(gen, "_fsync_dir", fsync_dir)
    monkeypatch.setattr(gen, "_fsync_file", fsync_file)
    monkeypatch.setattr(gen, "_os_replace", replace)
    return gen, usage_dir, pool_map, staged, calls


def test_commit_fsync_order_is_pinned(tmp_path, monkeypatch):
    # The exact durability order: removing any dir fsync (the mutant this
    # kills) changes this sequence. Fault tests below reuse the positions.
    gen, usage_dir, pool_map, staged, calls = _patched_commit_setup(
        tmp_path, monkeypatch)
    entry = gen.commit(usage_dir, pool_map, gen.now(), staged)
    assert entry["seq"] == 1
    usage = str(usage_dir)
    generations = str(usage_dir / "generations")
    assert calls == [
        ("mkdir", generations),
        ("fsync_dir", usage),      # after mkdir generations/
        ("fsync_file",),           # bundle tmp
        ("replace",),              # bundle rename
        ("fsync_dir", generations),
        ("fsync_file",),           # committed.log append
        ("fsync_dir", generations),  # the log entry is a new dir entry
        ("fsync_file",),           # manifest tmp
        ("replace",),              # manifest rename
        ("fsync_dir", usage),      # final: INDETERMINATE if this fails
    ]


def test_fsync_dir_really_fsyncs(tmp_path, monkeypatch):
    # The order pin above records calls to the wrapper; this pins that the
    # wrapper itself performs the syscall (gutting _fsync_dir's body —
    # the remove-the-dir-fsyncs mutant in its other form — fails here).
    import os as _os
    from swarph_cli.usage import generation as gen
    seen = []
    real_fsync = _os.fsync
    monkeypatch.setattr(_os, "fsync",
                        lambda fd: (seen.append(fd), real_fsync(fd))[1])
    gen._fsync_dir(tmp_path)
    assert len(seen) == 1


def test_bundle_fsync_failure_leaves_prior_generation(tmp_path, monkeypatch):
    gen, usage_dir, pool_map, staged, _calls = _patched_commit_setup(
        tmp_path, monkeypatch)
    real = gen._fsync_file
    seen: list = []

    def fail_first(fileno):
        seen.append(fileno)
        if len(seen) == 1:
            raise OSError("injected bundle fsync failure")
        return real(fileno)

    monkeypatch.setattr(gen, "_fsync_file", fail_first)
    try:
        gen.commit(usage_dir, pool_map, gen.now(), staged)
    except gen.CommitFailedError:
        pass
    else:  # pragma: no cover - the fault must raise
        raise AssertionError("expected CommitFailedError")
    assert not (usage_dir / "generation.json").exists()
    assert [p.name for p in (usage_dir / "generations").iterdir()
            if p.name.startswith("gen-")] == []
    assert gen.check_syncable(usage_dir) is None


def test_log_fsync_failure_leaves_prior_generation(tmp_path, monkeypatch):
    gen, usage_dir, pool_map, staged, _calls = _patched_commit_setup(
        tmp_path, monkeypatch)
    real = gen._fsync_file
    seen: list = []

    def fail_second(fileno):
        seen.append(fileno)
        if len(seen) == 2:
            raise OSError("injected log fsync failure")
        return real(fileno)

    monkeypatch.setattr(gen, "_fsync_file", fail_second)
    try:
        gen.commit(usage_dir, pool_map, gen.now(), staged)
    except gen.CommitFailedError:
        pass
    else:  # pragma: no cover - the fault must raise
        raise AssertionError("expected CommitFailedError")
    # The manifest never swapped, but the log line landed: this is the
    # documented log-ahead stuck state (no code path repairs it
    # implicitly) — the next sync refuses until an operator resets the
    # stream (delete the manifest, generations/, and the log together).
    assert not (usage_dir / "generation.json").exists()
    assert [line["seq"] for line in gen._read_log(usage_dir)] == [1]
    try:
        gen.check_syncable(usage_dir)
    except gen.CorruptStateError as exc:
        assert "log-only seqs [1]" in str(exc)
    else:  # pragma: no cover - the stuck state must refuse
        raise AssertionError("expected CorruptStateError")
    import shutil
    shutil.rmtree(usage_dir / "generations")
    restaged = gen.stage_inputs(usage_dir, pool_map)
    entry = gen.commit(usage_dir, pool_map, gen.now(), restaged)
    assert entry["seq"] == 1


def test_final_dir_fsync_failure_is_indeterminate_but_consistent(
        tmp_path, monkeypatch):
    gen, usage_dir, pool_map, staged, _calls = _patched_commit_setup(
        tmp_path, monkeypatch)
    real = gen._fsync_dir
    seen: list = []

    def fail_second_usage_fsync(path):
        if str(path) == str(usage_dir):
            seen.append(str(path))
            if len(seen) == 2:
                raise OSError("injected final dir fsync failure")
        return real(path)

    monkeypatch.setattr(gen, "_fsync_dir", fail_second_usage_fsync)
    try:
        gen.commit(usage_dir, pool_map, gen.now(), staged)
    except gen.IndeterminateError as exc:
        assert "INDETERMINATE" in str(exc)
    else:  # pragma: no cover - the fault must raise
        raise AssertionError("expected IndeterminateError")
    # The rename already happened: the state is fully consistent, so a
    # reader admits exactly it (and the next sync continues at seq 2).
    manifest = json.loads(
        (usage_dir / "generation.json").read_text(encoding="utf-8"))
    assert [e["seq"] for e in manifest["entries"]] == [1]
    _entry, bundle = gen.load_committed(usage_dir)
    assert bundle["seq"] == 1
    payload, has_invalid = gen.list_generations(usage_dir)
    assert not has_invalid
    restaged = gen.stage_inputs(usage_dir, pool_map)
    entry = gen.commit(usage_dir, pool_map, gen.now(), restaged)
    assert entry["seq"] == 2


def test_sync_maps_commit_errors_to_rc(tmp_path, monkeypatch, capsys):
    from swarph_cli.commands.usage import _build_parser, _run_sync
    from swarph_cli.usage import generation as gen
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

    monkeypatch.setattr(gen, "commit",
                        fail_commit(gen.CommitFailedError("injected")))
    assert run(("--json",)) == 1
    assert '"reason": "commit failed"' in capsys.readouterr().out

    monkeypatch.setattr(gen, "commit",
                        fail_commit(gen.CorruptStateError("injected")))
    assert run() == 2

    monkeypatch.setattr(gen, "commit",
                        fail_commit(
                            gen.IndeterminateError("INDETERMINATE: injected")))
    assert run() == 3
    captured = capsys.readouterr()
    assert "INDETERMINATE" in captured.err
    assert not GEN_LINE.search(captured.out), captured.out
    assert not GEN_LINE.search(captured.err), captured.err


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


# ── pin: lock-as-directory, unknown fields, canonical roots ───────────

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
    assert _latest_seq(state_root) == 1

    show = _show(state_root, home, tmp_path / "nosessions", "--json",
                 opencode_file=timer)
    assert show.returncode == 0, show.stderr
    assert json.loads(show.stdout)["rows"]
    # No writes at all: the tree is byte-identical (no snapshot file
    # created, no opencode refresh from the newer timer).
    assert _tree_snapshot(usage_dir) == before


def test_unknown_fields_rejected(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    bundle_path = (usage_dir / "generations"
                   / "gen-00000000000000000001.json")
    bundle_bytes = bundle_path.read_bytes()
    manifest_path = usage_dir / "generation.json"
    manifest_bytes = manifest_path.read_bytes()

    bundle = json.loads(bundle_bytes)
    bundle["zzz"] = 1
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n",
                           encoding="utf-8")
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "unknown fields" in view.stderr
    bundle_path.write_bytes(bundle_bytes)

    manifest = json.loads(manifest_bytes)
    manifest["zzz"] = 1
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n",
                             encoding="utf-8")
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "unknown fields" in view.stderr
    manifest_path.write_bytes(manifest_bytes)

    bundle = json.loads(bundle_bytes)
    bundle["files"]["openai.json"]["zzz"] = 1
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n",
                           encoding="utf-8")
    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "unknown fields" in view.stderr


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
    from swarph_cli.usage import generation as gen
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


# ── pin: unsupported platform keeps legacy behaviour ─────────────────────

def test_unsupported_platform_legacy_sync_and_view_refuse(
        tmp_path, monkeypatch, capsys):
    from swarph_cli.commands.usage import _build_parser, _run_generation
    from swarph_cli.commands.usage import _run_sync
    from swarph_cli.usage import generation as gen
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
    assert not (usage_dir / "generations").exists()
    assert not (usage_dir / "generation.json").exists()

    view_args = parser.parse_args(
        ["generation", "--state-root", str(state_root)])
    assert _run_generation(view_args) == 2
    captured = capsys.readouterr()
    assert "no committed generation" in captured.err


# ── verifier additions: digest recompute + completed_at are load-bearing ──

def test_swapped_file_contents_fail_only_on_bundle_digest(tmp_path: Path):
    # Swap two present files' (content, sha256, length) inside the bundle:
    # every per-file check and the pointer comparison still pass, so only
    # the name-bound bundle digest recompute can catch this.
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

    bundle_path = usage_dir / "generations" / "gen-00000000000000000001.json"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    a, b = bundle["files"]["openai.json"], bundle["files"]["opencode.json"]
    assert "content_b64" in a and "content_b64" in b
    bundle["files"]["openai.json"], bundle["files"]["opencode.json"] = b, a
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n",
                           encoding="utf-8")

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
    assert all(abs(r["age_h"] - 0.5) < 0.05 for r in rows), rows
