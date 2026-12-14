"""Card #2050: a slow /peers read must not resurrect a retired cell, nor hide a new one.

On 2026-12-14 the gateway stalled past wake_watchdog's 5 s /peers timeout. The failed
read made the watched set every state directory, so mistral (retired, inbox from Sep 9)
re-alerted on each stall, and the escalation copy went to drop-on-meta-edge 7 times.
Plan-review #9244 (gpt-ops) found that caching the enabled set made it an allowlist
(F1: a cell first seen during a stall went unwatched) and that an all-disabled live
answer, set(), was mistaken for a failed read (F2). The cache now holds tombstones:
the cells a good read excluded."""
from __future__ import annotations

import json

from swarph_cli.scripts import wake_watchdog as W


def _cells(tmp_path, *names):
    cells = {}
    for n in names:
        inbox = tmp_path / "state" / n / "mesh-sidecar" / "inbox.log"
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text("")
        cells[n] = str(inbox)
    return cells


def _pass(cells, state, live, cache):
    """One watchdog pass's membership step, in main()'s order."""
    return W.retain_registered(cells, state, W.remember_peer_names(live, cells, cache))


def test_a_good_read_wins_and_writes_its_exclusions(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    assert W.remember_peer_names({"lab-ovh"}, cells, cache) == {"lab-ovh"}
    assert json.loads(cache.read_text()) == ["mistral"]


def test_the_mistral_flap_is_gone(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    state = {"mistral": {"alerted": True}}
    assert set(_pass(cells, state, {"lab-ovh"}, cache)) == {"lab-ovh"}
    assert set(_pass(cells, state, None, cache)) == {"lab-ovh"}  # before #2050: mistral back as a fresh outage
    assert "mistral" not in state


def test_f1_a_cell_first_seen_during_a_stall_is_watched(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "old", "mistral")
    _pass(cells, {}, {"old"}, cache)
    cells = _cells(tmp_path, "old", "mistral", "new")  # new inbox appears, then the gateway stalls
    assert set(_pass(cells, {}, None, cache)) == {"old", "new"}


def test_f1_a_cell_registered_after_a_failed_cache_write_is_watched(tmp_path, monkeypatch):
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "old", "new")
    _pass(cells, {}, {"old"}, cache)  # tombstones: new (not yet registered)
    real = W.os.replace

    def refuse(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(W.os, "replace", refuse)
    assert set(_pass(cells, {}, {"old", "new"}, cache)) == {"old", "new"}  # live wins this pass
    monkeypatch.setattr(W.os, "replace", real)
    # stale tombstone for new survives the failed write; the next good read clears it
    assert set(_pass(cells, {}, {"old", "new"}, cache)) == {"old", "new"}
    assert set(_pass(cells, {}, None, cache)) == {"old", "new"}


def test_f2_a_live_all_disabled_answer_is_authoritative_and_remembered(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "old")
    _pass(cells, {}, {"old"}, cache)
    assert _pass(cells, {}, set(), cache) == {}  # the only peer disabled: honoured, not treated as a failed read
    assert _pass(cells, {}, None, cache) == {}   # and remembered for the next stall


def test_no_cache_keeps_the_old_fail_open(tmp_path):
    cache = tmp_path / "absent.peers.json"
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    assert W.remember_peer_names(None, cells, cache) is None
    assert _pass(cells, {}, None, cache) == cells


def test_an_unusable_cache_keeps_the_old_fail_open(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    for body in ("not json", "{}", '["ok", ""]', '["ok", 3]', "null"):
        cache.write_text(body)
        assert W.remember_peer_names(None, cells, cache) is None, body


def test_an_empty_tombstone_list_watches_everything(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "a", "b")
    _pass(cells, {}, {"a", "b"}, cache)
    assert json.loads(cache.read_text()) == []
    assert set(_pass(cells, {}, None, cache)) == {"a", "b"}


def test_main_feeds_the_result_to_retain_registered(monkeypatch, tmp_path):
    """Behavioural wiring: main() hands retain_registered what remember_peer_names returned."""
    seen = {}
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "wd.json"))
    _cells(tmp_path, "lab-ovh", "mistral")
    (tmp_path / "wd.json.peers.json").write_text('["mistral"]')
    monkeypatch.setattr(W, "enabled_peer_names", lambda *a, **k: None)

    def stop(cells, state, names):
        seen["names"] = names
        raise SystemExit(0)
    monkeypatch.setattr(W, "retain_registered", stop)
    try:
        W.main(["--dry-run"])
    except SystemExit:
        pass
    assert seen["names"] == {"lab-ovh"}
