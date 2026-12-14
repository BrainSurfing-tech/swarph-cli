"""Card #2050: a slow /peers read must not resurrect a retired cell, nor hide a live one.

On 2026-12-14 the gateway stalled past wake_watchdog's 5 s /peers timeout. The failed
read made the watched set every state directory, so mistral (retired, inbox from Sep 9)
re-alerted on each stall. The bar, agreed with plan-review on #2050 (post 124003 as
amended in DM 124007): tombstones live in the watchdog state (one file, one write per
pass); an authoritative read wins and only a live enable clears a tombstone; a failed
read watches every local cell except the tombstones; nothing usable means fail open."""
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


def _pass(cells, state, live):
    """One pass's membership step, in main()'s order."""
    return W.retain_registered(cells, state, W.remember_peer_names(live, cells, state))


def _tombs(state):
    return set(state[W.PEER_TOMBSTONES]["tombstones"])


def test_the_mistral_flap_is_gone(tmp_path):
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    state = {"mistral": {"alerted": True}}
    assert set(_pass(cells, state, {"lab-ovh"})) == {"lab-ovh"}
    assert set(_pass(cells, state, None)) == {"lab-ovh"}  # before #2050: mistral back as a fresh outage
    assert "mistral" not in state and _tombs(state) == {"mistral"}


def test_a_cell_first_seen_during_a_stall_is_watched(tmp_path):
    state = {}
    _pass(_cells(tmp_path, "old"), state, {"old"})
    cells = _cells(tmp_path, "old", "new")  # new inbox appears, then the gateway stalls
    assert set(_pass(cells, state, None)) == {"old", "new"}


def test_a_failed_read_after_a_live_enable_watches_the_cell(tmp_path):
    """(a) #9244's ordering: tombstoned, enabled live, then an immediate stall."""
    cells = _cells(tmp_path, "old", "new")
    state = {}
    _pass(cells, state, {"old"})
    assert _tombs(state) == {"new"}
    _pass(cells, state, {"old", "new"})
    assert _tombs(state) == set()
    assert set(_pass(cells, state, None)) == {"old", "new"}


def test_f3_a_tombstone_survives_a_good_read_with_the_inbox_missing(tmp_path):
    """(b) excluded, inbox gone at the next good read, inbox restored during a stall."""
    state = {}
    _pass(_cells(tmp_path, "lab-ovh", "mistral"), state, {"lab-ovh"})
    _pass({"lab-ovh": str(tmp_path / "state" / "lab-ovh" / "mesh-sidecar" / "inbox.log")}, state, {"lab-ovh"})
    assert _tombs(state) == {"mistral"}
    assert set(_pass(_cells(tmp_path, "lab-ovh", "mistral"), state, None)) == {"lab-ovh"}


def test_f2_a_live_all_disabled_answer_is_authoritative_and_remembered(tmp_path):
    """(c) set() is a real answer, not a failed read."""
    cells = _cells(tmp_path, "old")
    state = {}
    _pass(cells, state, {"old"})
    assert _pass(cells, state, set()) == {}
    assert _pass(cells, state, None) == {}


def test_e_persisted_in_the_state_file_reload_stall_and_alert(tmp_path):
    """(e) one source of truth: reload from disk, stall at once, then past GAP_SECONDS."""
    path = tmp_path / "wd.json"
    cells = _cells(tmp_path, "old", "new")
    state = W.load_state(path)
    _pass(cells, state, {"old"})                   # new tombstoned
    W.save_state(path, state)
    state = W.load_state(path)
    _pass(cells, state, {"old", "new"})            # new enabled live
    W.save_state(path, state)
    state = W.load_state(path)                     # restart
    watched = _pass(cells, state, None)            # immediate stall, no good read between
    assert set(watched) == {"old", "new"}
    assert W.scan(watched, [], state, 1000.0) == []
    late = _pass(cells, state, None)               # still stalled past the gap
    assert "new" in W.scan(late, [], state, 1000.0 + W.GAP_SECONDS + 1)
    assert json.loads(path.read_text())[W.PEER_TOMBSTONES] == {"tombstones": []}


def test_the_metadata_key_is_not_a_cell_and_survives_retain(tmp_path):
    cells = _cells(tmp_path, "lab-ovh")
    state = {}
    _pass(cells, state, {"lab-ovh"})
    _pass(cells, state, {"lab-ovh"})
    assert W.PEER_TOMBSTONES in state and W.PEER_TOMBSTONES not in _pass(cells, state, None)


def test_no_tombstones_keeps_the_old_fail_open(tmp_path):
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    assert W.remember_peer_names(None, cells, {}) is None
    assert _pass(cells, {}, None) == cells


def test_unusable_tombstones_keep_the_old_fail_open(tmp_path):
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    for meta in ("x", {}, {"tombstones": "mistral"}, {"tombstones": ["ok", ""]}, {"tombstones": [3]}):
        assert W.remember_peer_names(None, cells, {W.PEER_TOMBSTONES: meta}) is None, meta


def test_main_feeds_the_result_to_retain_registered(monkeypatch, tmp_path):
    """Behavioural wiring: main() hands retain_registered what remember_peer_names returned."""
    seen = {}
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(tmp_path / "wd.json"))
    _cells(tmp_path, "lab-ovh", "mistral")
    (tmp_path / "wd.json").write_text(json.dumps({W.PEER_TOMBSTONES: {"tombstones": ["mistral"]}}))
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
