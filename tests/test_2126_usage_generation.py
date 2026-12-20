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

import fcntl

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
    env["PATH"] = "/usr/bin:/bin"
    path_entries = [p for p in sys.path if p]
    env["PYTHONPATH"] = os.pathsep.join([SRC] + path_entries)
    for key in ("MESH_GATEWAY_URL", "MESH_GATEWAY_TOKEN", "SWARPH_SELF",
                "SWARPH_STATE_ROOT", "SWARPH_OPENCODE_USAGE_FILE",
                "SWARPH_USAGE_NOW"):
        env.pop(key, None)
    if extra:
        env.update(extra)
    return env


def _cli(*argv: str, state_root: Path, home: Path,
         extra_env: dict | None = None, timeout: int = 120):
    return subprocess.run(
        [sys.executable, "-m", "swarph_cli", "usage",
         *argv, "--state-root", str(state_root)],
        capture_output=True, text=True, timeout=timeout,
        env=_base_env(home, extra_env))


def _sync(state_root: Path, home: Path, sessions: Path, *,
          now: str | None = None, gateway: str | None = None,
          token: bool = False, as_json: bool = False,
          dry_run: bool = False, opencode_file: Path | None = None):
    extra: dict = {}
    if now is not None:
        extra["SWARPH_USAGE_NOW"] = now
    if token:
        extra["MESH_GATEWAY_TOKEN"] = "test-token"
    argv = ["sync", "--codex-sessions", str(sessions), "--as", "testcell"]
    if gateway is not None:
        argv += ["--gateway", gateway]
    if opencode_file is not None:
        argv += ["--opencode-file", str(opencode_file)]
    if as_json:
        argv += ["--json"]
    if dry_run:
        argv += ["--dry-run"]
    return _cli(*argv, state_root=state_root, home=home, extra_env=extra)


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


def _read_pointer(state_root: Path) -> dict:
    return json.loads(
        (state_root / "usage" / "generation.json").read_text(
            encoding="utf-8"))


# ── pin 1: success commits; view rows match show rows ────────────────────

def test_success_commits_pointer_bundle_and_view_matches_show(
        tmp_path: Path):
    """Codex-rollout sync commits seq 1; digest verifies by hand-recompute.

    The stdout generation tuple matches the pointer+bundle on disk, and
    the generation view rows match `show --json` rows for the same
    inputs (read_at pinned 2h back so the seconds between the two reads
    cannot cross a rounding boundary).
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

    pointer = _read_pointer(state_root)
    bundle = _read_bundle(state_root, 1)
    assert pointer["generation_id"] == generation_id == bundle["generation_id"]
    assert pointer["seq"] == seq == bundle["seq"] == 1
    assert pointer["completed_at"] == completed_at == bundle["completed_at"]
    assert pointer["digest"] == digest == bundle["digest"]
    assert pointer["bundle"] == "generations/gen-00000000000000000001.json"
    assert _hand_digest(bundle) == digest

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
    assert set(doc) == {"generation_id", "seq", "completed_at",
                        "digest", "state_root"}
    pointer = _read_pointer(state_root)
    assert doc["generation_id"] == pointer["generation_id"]
    assert doc["seq"] == pointer["seq"] == 1
    assert doc["completed_at"] == pointer["completed_at"]
    assert doc["digest"] == pointer["digest"]
    assert doc["state_root"] == str(state_root)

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

    assert [p.name for p in (usage_dir / "generations").iterdir()] == [
        "gen-00000000000000000001.json"]
    assert _read_pointer(state_root)["seq"] == 1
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
    assert _read_pointer(state_root)["seq"] == 1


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
    assert _read_pointer(state_root)["seq"] == 2
    assert _hand_digest(_read_bundle(state_root, 1))
    assert _hand_digest(_read_bundle(state_root, 2))


# ── pin 7: held .sync.lock blocks sync ────────────────────────────────────

def test_held_lock_blocks_sync(tmp_path: Path):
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
        assert _read_pointer(state_root)["seq"] == 1
    finally:
        holder.close()


# ── pin 8: clock rollback refuses ─────────────────────────────────────────

def test_clock_rollback_refuses_commit(tmp_path: Path):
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
    assert "regression" in rolled.stderr.lower(), rolled.stderr
    assert not GEN_LINE.search(rolled.stdout), rolled.stdout
    assert [p.name for p in (usage_dir / "generations").iterdir()] == [
        "gen-00000000000000000001.json"]
    assert _read_pointer(state_root)["seq"] == 1


# ── pin 9d: --list flags a corrupt older bundle; --id reads by id ──────

def test_list_reports_invalid_bundle_and_id_reads_older(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    first_id = _read_bundle(state_root, 1)["generation_id"]

    bundle_path = usage_dir / "generations" / "gen-00000000000000000001.json"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    last = bundle["digest"][-1]
    bundle["digest"] = bundle["digest"][:-1] + ("0" if last != "0" else "1")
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
    assert [p.name for p in (usage_dir / "generations").iterdir()] == [
        "gen-00000000000000000001.json"]


def test_corrupt_bundle_byte_fails_view_with_digest_mismatch(
        tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)

    bundle_path = usage_dir / "generations" / "gen-00000000000000000001.json"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    # Corrupt the recorded digest itself: every file entry still proves
    # against its own sha256, so only the bundle-level digest check
    # can catch this.
    last = bundle["digest"][-1]
    bundle["digest"] = bundle["digest"][:-1] + ("0" if last != "0" else "1")
    bundle_path.write_text(json.dumps(bundle, indent=2) + "\n",
                           encoding="utf-8")

    view = _generation(state_root, home)
    assert view.returncode == 2, view.stdout
    assert "digest" in view.stderr.lower(), view.stderr
    assert view.stdout == ""


def test_extra_unlisted_file_excluded_from_next_bundle(tmp_path: Path):
    state_root, home, usage_dir = _seeded_state(tmp_path)
    old_digest = _read_bundle(state_root, 1)["digest"]

    (usage_dir / "extra.json").write_text('{"hello": 1}', encoding="utf-8")
    nxt = _sync(state_root, home, tmp_path / "nosessions")
    assert nxt.returncode == 0, nxt.stderr
    bundle = _read_bundle(state_root, 2)
    assert "extra.json" not in bundle["files"]
    assert set(bundle["files"]) == {
        "claude.json", "google.json", "muse.json", "grok.json",
        "xai.json", "openai.json", "opencode.json"}
    assert bundle["digest"] == old_digest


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
            if _read_pointer(state_root)["seq"] < doc["generation"]["seq"]:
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


# ── pin 13: orphan bundle skipped, never reused ──────────────────────────

def test_orphan_bundle_skipped_by_next_seq(tmp_path: Path):
    state_root, home = tmp_path / "state", tmp_path / "home"
    home.mkdir()
    usage_dir = state_root / "usage"
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    read_at = _iso(t0 - timedelta(minutes=30))
    resets = _iso(t0 + timedelta(days=30))
    _write_openai(usage_dir, read_at, resets)
    fixed_now = t0.strftime("%Y-%m-%dT%H:%M:%SZ")

    for _ in range(4):
        proc = _sync(state_root, home, tmp_path / "nosessions",
                     now=fixed_now)
        assert proc.returncode == 0, proc.stderr
    pointer_at_4 = (usage_dir / "generation.json").read_bytes()
    fifth = _sync(state_root, home, tmp_path / "nosessions", now=fixed_now)
    assert fifth.returncode == 0, fifth.stderr
    assert _read_pointer(state_root)["seq"] == 5
    (usage_dir / "generation.json").write_bytes(pointer_at_4)

    nxt = _sync(state_root, home, tmp_path / "nosessions", now=fixed_now)
    assert nxt.returncode == 0, nxt.stderr
    match = GEN_LINE.search(nxt.stdout)
    assert match and int(match.group(2)) == 6, nxt.stdout
    assert _read_pointer(state_root)["seq"] == 6

    view = _generation(state_root, home, "--seq", "5")
    assert view.returncode == 0, view.stderr
    assert GEN_VIEW.search(view.stdout)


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
    assert _read_pointer(state_root)["seq"] == 1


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
