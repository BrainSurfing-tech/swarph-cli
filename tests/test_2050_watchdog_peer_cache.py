"""Card #2050: a slow /peers read must not resurrect a retired cell.

On 2026-12-14 the gateway stalled past wake_watchdog's 5 s /peers timeout. The failed
read made the watched set every state directory, so mistral (retired, inbox from Sep 9)
re-alerted on each stall, and the escalation copy went to drop-on-meta-edge 7 times."""
from __future__ import annotations

import json

from swarph_cli.scripts import wake_watchdog as W


def _cells(tmp_path, *names):
    cells = {}
    for n in names:
        inbox = tmp_path / "state" / n / "mesh-sidecar" / "inbox.log"
        inbox.parent.mkdir(parents=True)
        inbox.write_text("")
        cells[n] = str(inbox)
    return cells


def test_a_good_read_is_cached_and_returned(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    assert W.remember_peer_names({"lab-ovh", "gpt-ops"}, cache) == {"lab-ovh", "gpt-ops"}
    assert json.loads(cache.read_text()) == ["gpt-ops", "lab-ovh"]


def test_a_failed_read_uses_the_last_good_list(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    W.remember_peer_names({"lab-ovh"}, cache)
    assert W.remember_peer_names(None, cache) == {"lab-ovh"}


def test_the_mistral_flap_is_gone(tmp_path):
    """Good read, then a stall: the retired cell stays out and its alert record is not rebuilt."""
    cache = tmp_path / "wd.json.peers.json"
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    state = {"mistral": {"alerted": True}}
    good = W.retain_registered(cells, state, W.remember_peer_names({"lab-ovh"}, cache))
    assert set(good) == {"lab-ovh"} and "mistral" not in state
    stalled = W.retain_registered(cells, state, W.remember_peer_names(None, cache))
    assert set(stalled) == {"lab-ovh"}  # before #2050: {"lab-ovh", "mistral"}, a fresh outage


def test_no_cache_keeps_the_old_fail_open(tmp_path):
    cache = tmp_path / "absent.peers.json"
    cells = _cells(tmp_path, "lab-ovh", "mistral")
    assert W.remember_peer_names(None, cache) is None
    assert W.retain_registered(cells, {}, None) == cells


def test_an_unusable_cache_is_ignored(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    for body in ("not json", "{}", "[]", '["ok", ""]', '["ok", 3]'):
        cache.write_text(body)
        assert W.remember_peer_names(None, cache) is None, body


def test_an_empty_answer_never_overwrites_the_cache(tmp_path):
    cache = tmp_path / "wd.json.peers.json"
    W.remember_peer_names({"lab-ovh"}, cache)
    assert W.remember_peer_names(set(), cache) == {"lab-ovh"}
    assert json.loads(cache.read_text()) == ["lab-ovh"]


def test_main_wires_the_cache_beside_the_state_file():
    import inspect
    src = inspect.getsource(W.main)
    assert "remember_peer_names(names, state_path.with_name(state_path.name + \".peers.json\"))" in src
    assert src.index("remember_peer_names") < src.index("retain_registered(cells, state, names)")
