"""card #1955 — `swarph usage sync` feeds pools into the gateway roster.

Fake gateway capturing PUTs, fixture usage dirs + pool maps. Fresh pools
write every listed cell with the exact payload; stale-by-own-cadence,
missing, malformed, and spend-only pools write nothing (one skip line
each) while other pools still sync; --dry-run prints the writes and
performs none; mapping uses cells only.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from swarph_cli.commands import usage as usage_cmd
from swarph_cli import usage_roster

NOW = datetime.now(timezone.utc)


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
