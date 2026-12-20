"""card #1955 — `swarph usage sync` feeds pools into the gateway roster.

Fake gateway capturing PUTs, fixture usage dirs + pool maps. Fresh pools
write every listed cell with the exact payload (one merged write per peer
across pools, max headline wins, ties to the first pool); the peer path
segment is URL-quoted; stale-by-own-cadence,
missing, malformed, and spend-only pools write nothing (one skip line
each) while other pools still sync; --dry-run prints the writes and
performs none; mapping uses cells only. Fresh windows with an unknown
reset ride along with resets_at null (never dropped); expired-reset
windows are carried too (the gateway excludes them). A future read_at is
stale, never fresh. --dry-run says plainly it previews the EXISTING
files. The push writes as the quota-writer service identity.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from swarph_cli.commands import usage as usage_cmd
from swarph_cli import usage_roster

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def _hide_host_muse_binary(tmp_path, monkeypatch):
    """Mirror test_1984's hermetic PATH/HOME.

    The scheduling host may have a real `muse` binary; card #2126 makes
    a found-but-failing binary a failed acquisition (sync rc 1). These
    tests assume the source is genuinely absent (skipped, rc 0), so hide
    the host binary: an empty PATH dir plus a HOME with no user bin.
    ``site.getuserbase()`` caches its answer process-wide on first call
    (and prefers PYTHONUSERBASE over HOME), so scrubbing the environment
    is not enough in-process: point the lookup itself at the tmp dir.
    """
    import site
    monkeypatch.setenv("PATH", str(tmp_path / "no-bin"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path))
    monkeypatch.setattr(site, "getuserbase", lambda: str(tmp_path))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _pool_map(pools) -> dict:
    return {"version": 1, "stale_after_hours": 6, "pools": pools}


def _pool(name, *, cells, files, stale_after_hours=6, providers=()):
    entry = {"pool": name, "cells": list(cells), "files": list(files),
             "stale_after_hours": stale_after_hours}
    if providers:
        entry["providers"] = list(providers)
    return entry


def _windows_file(path: Path, *, read_at: str, windows: dict,
                  provider: str = "test-prov") -> None:
    path.write_text(json.dumps({
        "provider": provider, "source": "test", "read_at": read_at,
        "windows": {name: {"used_percentage": pct, "resets_at": reset}
                    for name, (pct, reset) in windows.items()}},
    ), encoding="utf-8")


def _fixture(tmp_path: Path, *, pools, files: dict) -> Path:
    """A state-root whose usage/ holds the pool-map override + files."""
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(exist_ok=True)
    (usage_dir / ".pools.local.json").write_text(
        json.dumps(_pool_map(pools)), encoding="utf-8")
    for name, body in files.items():
        target = usage_dir / name
        if isinstance(body, str):
            target.write_text(body, encoding="utf-8")
        else:
            _windows_file(target, **body)
    return tmp_path


def _standard(tmp_path: Path):
    """Alpha fresh (two windows), beta stale, gamma missing, delta malformed."""
    now = datetime.now(timezone.utc)
    future = _iso(now + timedelta(days=7))
    pools = [
        _pool("Alpha", cells=["cell-a", "cell-b"], files=["alpha.json"],
              stale_after_hours=6, providers=["prov-alpha"]),
        _pool("Beta", cells=["cell-c"], files=["beta.json"],
              stale_after_hours=1),
        _pool("Gamma", cells=["cell-g"], files=["gamma.json"]),
        _pool("Delta", cells=["cell-d"], files=["delta.json"]),
    ]
    state_root = _fixture(tmp_path, pools=pools, files={
        "alpha.json": {
            "read_at": _iso(now - timedelta(minutes=30)),
            "windows": {"w1": (40.0, future), "w2": (87.5, future)}},
        "beta.json": {
            "read_at": _iso(now - timedelta(hours=2)),
            "windows": {"w": (50.0, future)}},
        "delta.json": "{not json",
    })
    return state_root, pools


def _run_sync(state_root: Path, monkeypatch, puts: list, *,
              extra=(), token="tok"):
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", token)
    monkeypatch.setattr(
        usage_cmd, "_http_put_json",
        lambda url, body, tok, **kw: (puts.append((url, body, tok)) or (200, {})))
    rc = usage_cmd.run_usage(["sync", "--state-root", str(state_root),
                              "--gateway", "http://gw:8788",
                              "--as", "testcell", *extra])
    return rc


# ── planning ─────────────────────────────────────────────────────────────

def test_fresh_pool_writes_every_cell_with_exact_payload(tmp_path):
    state_root, _pools = _standard(tmp_path)
    usage_dir = state_root / "usage"
    from swarph_cli.usage import load_pool_map
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map,
        now=datetime.now(timezone.utc))
    by_peer = {w["peer"]: w for w in writes}
    assert set(by_peer) == {"cell-a", "cell-b"}
    for peer in ("cell-a", "cell-b"):
        body = by_peer[peer]["body"]
        # Headline is the tightest (max) window, exactly as a float.
        assert body["quota_used_pct"] == 87.5
        assert isinstance(body["quota_as_of"], str) and body["quota_as_of"]
        assert body["quota_as_of"] == body["quota_windows"][0]["as_of"]
        assert body["quota_windows"] == [
            {"used_pct": 40.0, "resets_at": body["quota_windows"][0]["resets_at"],
             "as_of": body["quota_as_of"], "stale_after_hours": 6.0},
            {"used_pct": 87.5, "resets_at": body["quota_windows"][1]["resets_at"],
             "as_of": body["quota_as_of"], "stale_after_hours": 6.0},
        ]
    skip_pools = {s["pool"]: s["reason"] for s in skips}
    assert set(skip_pools) == {"Beta", "Gamma", "Delta"}
    assert "stale" in skip_pools["Beta"]
    assert "missing" in skip_pools["Gamma"]
    assert "malformed" in skip_pools["Delta"]


def test_cells_only_mapping_ignores_provider_names(tmp_path):
    from swarph_cli.usage import load_pool_map
    now = datetime.now(timezone.utc)
    future = _iso(now + timedelta(days=7))
    state_root = _fixture(tmp_path, pools=[
        _pool("P", cells=["cell-p"], files=["p.json"], providers=["muse"]),
    ], files={"p.json": {
        "read_at": _iso(now - timedelta(minutes=5)),
        "windows": {"w": (12.0, future)}, "provider": "muse"}})
    pool_map = load_pool_map(state_root / "usage")
    writes, _skips = usage_roster.plan_roster_writes(
        usage_dir=state_root / "usage", pool_map=pool_map, now=now)
    assert [w["peer"] for w in writes] == ["cell-p"]
    # A peer named exactly like the provider gets nothing: providers are
    # never a peer mapping.
    assert "muse" not in [w["peer"] for w in writes]


def test_spend_only_pool_yields_no_percentage_windows(tmp_path):
    from swarph_cli.usage import load_pool_map
    now = datetime.now(timezone.utc)
    usage_dir = tmp_path / "usage"
    usage_dir.mkdir(exist_ok=True)
    (usage_dir / ".pools.local.json").write_text(json.dumps(_pool_map([
        _pool("Spend", cells=["cell-s"], files=["spend.json"]),
    ])), encoding="utf-8")
    (usage_dir / "spend.json").write_text(json.dumps({
        "provider": "xai-api", "read_at": _iso(now - timedelta(minutes=5)),
        "windows": {"day": {"resets_at": _iso(now + timedelta(hours=1))}}}),
        encoding="utf-8")
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map, now=now)
    assert writes == []
    assert len(skips) == 1 and "percentage" in skips[0]["reason"]


# ── command surface ──────────────────────────────────────────────────────

def test_sync_pushes_fresh_and_skips_rest(tmp_path, monkeypatch, capsys):
    state_root, _pools = _standard(tmp_path)
    puts: list = []
    rc = _run_sync(state_root, monkeypatch, puts)
    assert rc == 0
    out = capsys.readouterr().out
    assert {u for u, _b, _t in puts} == {
        "http://gw:8788/roster/cell-a", "http://gw:8788/roster/cell-b"}
    _url, body, tok = puts[0]
    assert tok == "tok"
    assert body["quota_used_pct"] == 87.5
    assert len(body["quota_windows"]) == 2
    assert all(w["stale_after_hours"] == 6.0 for w in body["quota_windows"])
    assert "pool Beta: skipped (stale by own cadence" in out
    assert "pool Gamma: skipped (missing pool file)" in out
    assert "pool Delta: skipped (malformed JSON in pool file)" in out
    assert "roster push: 2 write(s)." in out


def test_stale_pool_never_brakes_into_a_write(tmp_path, monkeypatch, capsys):
    # Beta is stale AND would be >= any brake: still zero writes for it.
    state_root, _pools = _standard(tmp_path)
    usage_dir = state_root / "usage"
    now = datetime.now(timezone.utc)
    (usage_dir / "beta.json").write_text(json.dumps({
        "provider": "p", "source": "t",
        "read_at": _iso(now - timedelta(hours=2)),
        "windows": {"w": {"used_percentage": 99.0,
                          "resets_at": _iso(now + timedelta(days=7))}}}),
        encoding="utf-8")
    puts: list = []
    rc = _run_sync(state_root, monkeypatch, puts)
    assert rc == 0
    assert all("/cell-c" not in u for u, _b, _t in puts)


def test_dry_run_prints_writes_and_performs_none(tmp_path, monkeypatch, capsys):
    state_root, _pools = _standard(tmp_path)
    puts: list = []
    monkeypatch.setattr(
        usage_cmd, "_http_put_json",
        lambda url, body, tok, **kw: (puts.append((url, body)) or (200, {})))
    # No token, no gateway: dry-run plans locally and needs neither.
    rc = usage_cmd.run_usage(["sync", "--state-root", str(state_root),
                              "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry-run: would PUT /roster/cell-a " in out
    assert "dry-run: would PUT /roster/cell-b " in out
    assert '"quota_used_pct": 87.5' in out
    assert '"stale_after_hours": 6.0' in out
    assert puts == []
    # Dry-run performs zero file writes too.
    assert not (state_root / "usage" / "openai.json").exists()


def test_sync_without_token_skips_push_rc0(tmp_path, monkeypatch, capsys):
    state_root, _pools = _standard(tmp_path)
    rc = usage_cmd.run_usage(["sync", "--state-root", str(state_root)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "roster push skipped" in err


def test_put_failure_is_loud(tmp_path, monkeypatch, capsys):
    state_root, _pools = _standard(tmp_path)
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", "tok")
    monkeypatch.setattr(
        usage_cmd, "_http_put_json", lambda url, body, tok, **kw: (500, {}))
    rc = usage_cmd.run_usage(["sync", "--state-root", str(state_root),
                              "--gateway", "http://gw:8788",
                              "--as", "testcell"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "roster push failed for: cell-a, cell-b" in err


def test_cell_in_no_pool_is_never_written(tmp_path, monkeypatch):
    state_root, _pools = _standard(tmp_path)
    puts: list = []
    _run_sync(state_root, monkeypatch, puts)
    assert all("/cell-ghost" not in u for u, _b, _t in puts)
    assert {u.rsplit("/", 1)[-1] for u, _b, _t in puts} <= {
        "cell-a", "cell-b"}


def test_dry_run_flag_registered():
    args = usage_cmd._build_parser().parse_args(["sync", "--dry-run"])
    assert args.action == "sync" and args.dry_run is True
    args = usage_cmd._build_parser().parse_args(["sync"])
    assert args.dry_run is False


# ── unknown / expired resets ride the sync path ────────────────────────

def test_fresh_window_with_unknown_reset_reaches_roster(tmp_path):
    """A fresh 99% window with no reset is never dropped: it reaches the
    roster plan with resets_at null and becomes the headline."""
    from swarph_cli.usage import load_pool_map
    now = datetime.now(timezone.utc)
    state_root = _fixture(tmp_path, pools=[
        _pool("Myst", cells=["cell-m"], files=["m.json"]),
    ], files={"m.json": {
        "read_at": _iso(now - timedelta(minutes=5)),
        "windows": {"w": (99.0, None)}}})
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map, now=now)
    assert skips == []
    assert [w["peer"] for w in writes] == ["cell-m"]
    body = writes[0]["body"]
    assert body["quota_used_pct"] == 99.0
    assert body["quota_windows"] == [{
        "used_pct": 99.0, "resets_at": None, "as_of": body["quota_as_of"],
        "stale_after_hours": 6.0}]


def test_expired_reset_window_carried_gateway_excludes(tmp_path):
    """Policy: an expired-reset window is CARRIED in the plan (the gateway
    excludes expired resets itself when it reads the number)."""
    from swarph_cli.usage import load_pool_map
    now = datetime.now(timezone.utc)
    state_root = _fixture(tmp_path, pools=[
        _pool("Old", cells=["cell-o"], files=["o.json"]),
    ], files={"o.json": {
        "read_at": _iso(now - timedelta(minutes=5)),
        "windows": {"w": (99.0, _iso(now - timedelta(hours=1)))}}})
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map, now=now)
    assert skips == []
    assert writes[0]["body"]["quota_used_pct"] == 99.0
    from swarph_cli.usage import parse_time
    carried = parse_time(writes[0]["body"]["quota_windows"][0]["resets_at"])
    assert carried is not None
    assert abs((carried - (now - timedelta(hours=1))).total_seconds()) < 60


# ── negative age is stale ──────────────────────────────────────────────

def test_future_read_at_is_stale_never_fresh(tmp_path):
    """A read_at in the future (negative age) is skew, not current data:
    the row is stale and the pool is skipped, not pushed."""
    from swarph_cli.usage import collect_rows, load_pool_map
    now = datetime.now(timezone.utc)
    state_root = _fixture(tmp_path, pools=[
        _pool("Fut", cells=["cell-f"], files=["f.json"]),
    ], files={"f.json": {
        "read_at": _iso(now + timedelta(hours=1)),
        "windows": {"w": (10.0, _iso(now + timedelta(days=7)))}}})
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    rows = collect_rows(usage_dir=usage_dir, pool_map=pool_map, now=now,
                       snapshot={"readings": {}})
    fut = [r for r in rows if r["pool"] == "Fut"]
    assert len(fut) == 1
    assert fut[0]["age_h"] < 0
    assert fut[0]["stale"] is True
    assert fut[0]["status"] == "stale"
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map, now=now)
    assert writes == []
    assert len(skips) == 1 and "stale" in skips[0]["reason"]


# ── dry-run parity wording ─────────────────────────────────────────────

def test_dry_run_help_states_existing_preview():
    text = usage_cmd._build_parser().format_help()
    assert "EXISTING" in text
    assert "refreshes" in text
    assert "ZERO writes" in text


def test_dry_run_output_states_existing_preview(tmp_path, capsys):
    state_root, _pools = _standard(tmp_path)
    rc = usage_cmd.run_usage(["sync", "--state-root", str(state_root),
                              "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "EXISTING" in out
    assert "may differ" in out


# ── one service identity: quota-writer ─────────────────────────────────

def test_sync_help_and_skip_name_quota_writer(tmp_path, capsys):
    assert "quota-writer" in usage_cmd._build_parser().format_help()
    state_root, _pools = _standard(tmp_path)
    rc = usage_cmd.run_usage(["sync", "--state-root", str(state_root)])
    assert rc == 0
    assert "quota-writer" in capsys.readouterr().err


# ── one write per peer across pools ─────────────────────────────────────

def _two_pool_shared_peer(tmp_path, *, hi=90.0, lo=40.0):
    now = datetime.now(timezone.utc)
    future = _iso(now + timedelta(days=7))
    pools = [
        _pool("Hi", cells=["shared", "hi-only"], files=["hi.json"]),
        _pool("Lo", cells=["shared", "lo-only"], files=["lo.json"]),
    ]
    state_root = _fixture(tmp_path, pools=pools, files={
        "hi.json": {
            "read_at": _iso(now - timedelta(minutes=5)),
            "windows": {"w": (hi, future)}},
        "lo.json": {
            "read_at": _iso(now - timedelta(minutes=5)),
            "windows": {"w": (lo, future)}},
    })
    return state_root


def test_peer_in_two_pools_yields_single_max_write(tmp_path):
    """A peer listed in several pools gets ONE roster write carrying the
    max across its pools — never sequential overwrites."""
    from swarph_cli.usage import load_pool_map
    state_root = _two_pool_shared_peer(tmp_path)
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map,
        now=datetime.now(timezone.utc))
    assert skips == []
    by_peer = {w["peer"]: w for w in writes}
    assert set(by_peer) == {"shared", "hi-only", "lo-only"}
    merged = by_peer["shared"]
    assert merged["body"]["quota_used_pct"] == 90.0
    assert merged["pool"] == "Hi"
    # The single merged write carries EVERY mapped fresh window from ALL
    # the peer's pools (pool-map order), not just the winning pool's.
    assert [w["used_pct"] for w in merged["body"]["quota_windows"]] == [
        90.0, 40.0]
    # Single-pool peers keep exactly their own pool's windows.
    assert [w["used_pct"]
            for w in by_peer["hi-only"]["body"]["quota_windows"]] == [90.0]
    assert by_peer["lo-only"]["body"]["quota_used_pct"] == 40.0


def test_merge_tie_prefers_first_pool_in_map_order(tmp_path):
    """Equal headlines: the first pool in pool-map order wins (stated
    tie-break, deterministic — never iteration order)."""
    from swarph_cli.usage import load_pool_map
    state_root = _two_pool_shared_peer(tmp_path, hi=50.0, lo=50.0)
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    writes, _skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map,
        now=datetime.now(timezone.utc))
    by_peer = {w["peer"]: w for w in writes}
    assert by_peer["shared"]["pool"] == "Hi"
    assert by_peer["shared"]["body"]["quota_used_pct"] == 50.0


def test_dry_run_prints_single_merged_write_per_peer(tmp_path, capsys):
    """Dry-run prints the same single merged write per peer."""
    state_root = _two_pool_shared_peer(tmp_path)
    rc = usage_cmd.run_usage(["sync", "--state-root", str(state_root),
                              "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("would PUT /roster/shared ") == 1
    assert '"quota_used_pct": 90.0' in out


def test_sync_pushes_single_merged_put_per_peer(tmp_path, monkeypatch):
    """The real push also performs exactly one PUT per peer."""
    state_root = _two_pool_shared_peer(tmp_path)
    puts: list = []
    rc = _run_sync(state_root, monkeypatch, puts)
    assert rc == 0
    urls = [u for u, _b, _t in puts]
    assert sorted(urls) == [
        "http://gw:8788/roster/hi-only",
        "http://gw:8788/roster/lo-only",
        "http://gw:8788/roster/shared",
    ]
    shared = [b for u, b, _t in puts if u.endswith("/roster/shared")]
    assert len(shared) == 1 and shared[0]["quota_used_pct"] == 90.0


# ── URL-quoted peer segment ─────────────────────────────────────────────

def test_roster_push_url_quotes_peer_segment(tmp_path, monkeypatch):
    """A peer name needing quoting stays one path segment on the wire."""
    assert usage_cmd._peer_path_segment("cell a/b") == "cell%20a%2Fb"
    assert usage_cmd._peer_path_segment("cell-a") == "cell-a"
    now = datetime.now(timezone.utc)
    future = _iso(now + timedelta(days=7))
    state_root = _fixture(tmp_path, pools=[
        _pool("Q", cells=["cell a/b"], files=["q.json"]),
    ], files={"q.json": {
        "read_at": _iso(now - timedelta(minutes=5)),
        "windows": {"w": (10.0, future)}}})
    puts: list = []
    rc = _run_sync(state_root, monkeypatch, puts)
    assert rc == 0
    assert [u for u, _b, _t in puts] == [
        "http://gw:8788/roster/cell%20a%2Fb"]


# ── honest skip reasons ─────────────────────────────────────────────────

def test_future_read_skip_names_clock_skew(tmp_path):
    """A future-dated pool's single skip line names the clock skew, not a
    cadence comparison against a negative age."""
    from swarph_cli.usage import load_pool_map
    now = datetime.now(timezone.utc)
    state_root = _fixture(tmp_path, pools=[
        _pool("Fut", cells=["cell-f"], files=["f.json"]),
    ], files={"f.json": {
        "read_at": _iso(now + timedelta(hours=1)),
        "windows": {"w": (10.0, _iso(now + timedelta(days=7)))}}})
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map, now=now)
    assert writes == []
    assert len(skips) == 1
    assert "future" in skips[0]["reason"]
    assert "stale by own cadence" not in skips[0]["reason"]


# ── merged multi-pool write: every pool's windows ride one PUT ──────────

def test_shared_peer_merged_write_carries_every_pool_window(tmp_path):
    """Item 1: a peer in two pools gets ONE write carrying EVERY mapped
    fresh window from ALL its pools — each window keeps its own pool's
    as_of and stale_after_hours. The headline is the max across the
    merged windows; quota_as_of is the max window's own read_at; the
    winning pool names the write (ties: first pool in map order)."""
    from swarph_cli.usage import load_pool_map
    now = datetime.now(timezone.utc)
    future = _iso(now + timedelta(days=7))
    read_a = _iso(now - timedelta(minutes=5))
    read_b = _iso(now - timedelta(minutes=10))
    pools = [
        _pool("PoolA", cells=["shared", "a-only"], files=["a.json"],
              stale_after_hours=6),
        _pool("PoolB", cells=["shared", "b-only"], files=["b.json"],
              stale_after_hours=12),
    ]
    state_root = _fixture(tmp_path, pools=pools, files={
        "a.json": {"read_at": read_a, "windows": {"w": (90.0, future)}},
        "b.json": {"read_at": read_b,
                   "windows": {"v": (40.0, future), "w": (97.0, future)}},
    })
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map, now=now)
    assert skips == []
    by_peer = {w["peer"]: w for w in writes}
    assert set(by_peer) == {"shared", "a-only", "b-only"}
    merged = by_peer["shared"]
    assert merged["pool"] == "PoolB"
    body = merged["body"]
    assert body["quota_used_pct"] == 97.0
    from swarph_cli.usage import parse_time
    as_ofs = [w["as_of"] for w in body["quota_windows"]]
    # Each window keeps its own pool's read_at (normalised by collect_rows):
    # PoolA's window differs from PoolB's, and both parse back to the inputs.
    assert as_ofs[0] != as_ofs[1]
    assert abs((parse_time(as_ofs[0]) - parse_time(read_a)).total_seconds()) < 60
    assert abs((parse_time(as_ofs[1]) - parse_time(read_b)).total_seconds()) < 60
    # quota_as_of is the max window's own read_at.
    assert body["quota_as_of"] == as_ofs[2]
    assert [(w["used_pct"], w["stale_after_hours"])
            for w in body["quota_windows"]] == [
        (90.0, 6.0),
        (40.0, 12.0),
        (97.0, 12.0),
    ]
    # Single-pool peers keep exactly their own pool's windows.
    assert [(w["used_pct"], w["stale_after_hours"])
            for w in by_peer["a-only"]["body"]["quota_windows"]] == [
        (90.0, 6.0)]
    assert by_peer["b-only"]["body"]["quota_used_pct"] == 97.0


def test_shared_peer_expired_max_still_carries_current_window(tmp_path):
    """Item 1's motivating case: pool A's headline 99 window is
    expired-reset while pool B's 97 is current — the single merged write
    carries BOTH pools' windows (the gateway excludes the expired one
    itself), so the brake still sees the live 97."""
    from swarph_cli.usage import load_pool_map
    now = datetime.now(timezone.utc)
    expired = _iso(now - timedelta(hours=1))
    future = _iso(now + timedelta(days=7))
    read_a = _iso(now - timedelta(minutes=5))
    read_b = _iso(now - timedelta(minutes=10))
    pools = [
        _pool("ExpA", cells=["shared"], files=["a.json"],
              stale_after_hours=6),
        _pool("CurB", cells=["shared"], files=["b.json"],
              stale_after_hours=6),
    ]
    state_root = _fixture(tmp_path, pools=pools, files={
        "a.json": {"read_at": read_a, "windows": {"old": (99.0, expired)}},
        "b.json": {"read_at": read_b, "windows": {"cur": (97.0, future)}},
    })
    usage_dir = state_root / "usage"
    pool_map = load_pool_map(usage_dir)
    writes, skips = usage_roster.plan_roster_writes(
        usage_dir=usage_dir, pool_map=pool_map, now=now)
    assert skips == []
    assert len(writes) == 1
    body = writes[0]["body"]
    assert writes[0]["peer"] == "shared"
    from swarph_cli.usage import parse_time
    # Both pools' windows ride the one PUT, in pool-map order.
    assert [w["used_pct"] for w in body["quota_windows"]] == [99.0, 97.0]
    assert abs((parse_time(body["quota_windows"][0]["resets_at"])
                - parse_time(expired)).total_seconds()) < 60
    assert abs((parse_time(body["quota_windows"][1]["resets_at"])
                - parse_time(future)).total_seconds()) < 60
    # Headline is the max across the carried windows, as_of its read_at.
    assert body["quota_used_pct"] == 99.0
    assert body["quota_as_of"] == body["quota_windows"][0]["as_of"]
    assert abs((parse_time(body["quota_as_of"])
                - parse_time(read_a)).total_seconds()) < 60
