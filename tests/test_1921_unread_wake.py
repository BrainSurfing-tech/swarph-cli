"""Card #1921: the wake watchdog's unread-age leg and the allowlisted restart.

The gpt-ops 12-02 shape: swarph-monitor@gpt-ops was running, so the
watchdog credited a reader, while the cell's DM unread count sat above 0
for 30 h. These tests drive the REAL main() with a fake process listing
(a live watcher), fake unread counts and a recorder at the subprocess
boundary. They never need to launch the Linux systemd commands.
"""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import swarph_cli.commands.watchdog as wd
import swarph_cli.scripts.wake_watchdog as w

CELL = "gpt-ops"
H = 3600.0
T0 = 1_700_000_000.0
UNIT = f"swarph-monitor@{CELL}.service"
WAKER = f"swarph-codex-waker@{CELL}.timer"
REAL_PEERS = w.enabled_peer_names


def _allowlist_mode(path, mode, monkeypatch):
    if os.name != "nt":
        path.chmod(mode)
        return

    # Windows chmod can toggle read-only, not POSIX owner/group/other bits.
    # Simulate this one file's mode for the Linux allowlist policy under test.
    class WatchdogOS:
        def __getattr__(self, name):
            return getattr(os, name)

        def lstat(self, candidate, *args, **kwargs):
            info = os.lstat(candidate, *args, **kwargs)
            if os.fspath(candidate) != os.fspath(path):
                return info
            return SimpleNamespace(st_mode=stat.S_IFMT(info.st_mode) | mode, st_uid=info.st_uid)

    monkeypatch.setattr(w, "os", WatchdogOS())


class Rig:
    def __init__(self, tmp_path: Path, monkeypatch, cells=(CELL,), watched=(CELL,), allow=None,
                 escalate="drop-on-meta-edge", sender="lab-ovh"):
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        self.calls = []

        def record(argv, **kwargs):
            self.calls.append(tuple(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        monkeypatch.setattr(w, "subprocess", SimpleNamespace(
            run=record, TimeoutExpired=subprocess.TimeoutExpired,
        ))
        monkeypatch.setenv("SWARPH_BIN", "swarph")
        root = tmp_path / "state"
        self.inboxes = {}
        for c in cells:
            d = root / c / "mesh-sidecar"
            d.mkdir(parents=True)
            (d / "inbox.log").write_text("")
            self.inboxes[c] = str(d / "inbox.log")
        monkeypatch.setenv("SWARPH_STATE_ROOT", str(root))
        self.state_path = tmp_path / "wd.json"
        monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(self.state_path))
        monkeypatch.setenv("MESH_GATEWAY_URL", "http://gw.invalid:8788")
        self.allow_path = tmp_path / "allow.json"
        monkeypatch.setenv(w.RESTART_ALLOWLIST_ENV, str(self.allow_path))
        if allow is not None:
            self.write_allow(allow)
        self.clock = {"now": T0}
        monkeypatch.setattr(w, "_clock", lambda: self.clock["now"])
        monkeypatch.setattr(w, "enabled_peer_names", lambda gw, tok: set(cells) | {sender, escalate})
        monkeypatch.setattr(w, "_bearer", lambda *_: "fixture-token")
        lines = [f"tail -n 0 -F {self.inboxes[c]} | python -m swarph_cli.scripts.dm_notify_filter"
                 for c in watched]
        monkeypatch.setattr(w, "_process_cmdlines", lambda proc_root=None: list(lines))
        monkeypatch.setattr(w, "_timer_lines", lambda: [])
        monkeypatch.setattr(w, "_crontab", lambda: "")
        self.counts = {c: 0 for c in cells}
        self.count_calls = []

        def count(gateway, peer, token):
            self.count_calls.append((peer, token))
            return self.counts.get(peer)
        monkeypatch.setattr(wd, "_gateway_unread_via_count", count)
        monkeypatch.setattr(wd, "_read_service_token", lambda: "svc-watchdog-token")
        self.args = ["--as", sender, "--escalate", escalate]

    def write_allow(self, data, mode=0o600):
        self.allow_path.write_text(json.dumps(data), encoding="utf-8")
        _allowlist_mode(self.allow_path, mode, self.monkeypatch)

    def run(self, at_h: float, *extra: str) -> int:
        self.clock["now"] = T0 + at_h * H
        return w.main([*self.args, *extra])

    def argv(self) -> list[str]:
        return [" ".join(args) for args in self.calls]

    def restarts(self) -> list[str]:
        return [a for a in self.argv() if a.startswith("systemctl ")]

    def alerts(self) -> list[str]:
        return [a for a in self.argv() if a.startswith("swarph ") and "unread" in a.lower()
                or a.startswith("swarph ") and "nothing consumed" in a]

    def state(self) -> dict:
        return json.loads(self.state_path.read_text())


def _flat_for(rig: Rig, hours: list[float], n=5):
    rig.counts[CELL] = n
    for h in hours:
        rig.run(h)


# -- detection -------------------------------------------------------------------

@pytest.mark.parametrize("series,stuck", [
    ([5, 5, 5, 5], True),          # flat
    ([1, 2, 4, 9], True),          # rising is not consumption
    ([9, 8, 9, 9], False),         # a decrease restarts the clock
    ([5, 5, 0, 5], False),         # a drain to 0 ends it
])
def test_unread_scan_shapes(series, stuck):
    state = {}
    hits = []
    for i, n in enumerate(series):
        hits = w.unread_scan({CELL: n}, state, T0 + i * 1.1 * H)
    assert (hits == [CELL]) is stuck, (series, state)


def test_three_hours_exactly_is_not_yet_stuck_and_none_changes_nothing():
    state = {}
    w.unread_scan({CELL: 3}, state, T0)
    assert w.unread_scan({CELL: 3}, state, T0 + 3 * H) == []
    assert w.unread_scan({CELL: None}, state, T0 + 3 * H + 60) == []
    assert state[CELL]["unread"]["since"] == T0, "an unreadable count neither starts nor ends a run"
    assert w.unread_scan({CELL: 3}, state, T0 + 3 * H + 120) == [CELL]


def test_the_count_is_read_as_the_watchdog_identity(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    rig.run(0)
    assert rig.count_calls == [(CELL, "svc-watchdog-token")]


# -- the gpt-ops 12-02 shape ---------------------------------------------------------

def test_live_monitor_with_flat_unread_restarts_once_then_alerts(tmp_path, monkeypatch, capsys):
    rig = Rig(tmp_path, monkeypatch, allow={"cells": {CELL: [UNIT, WAKER]}})
    _flat_for(rig, [0, 1, 2, 3])
    assert rig.restarts() == [] and rig.alerts() == [], "not stuck before 3 h"
    rig.run(3.05)                                     # first stuck pass: the one restart
    assert rig.restarts() == [f"systemctl --user restart {UNIT}", f"systemctl --user restart {WAKER}"]
    assert rig.alerts() == []
    rig.run(3.2)                                      # inside the grace: nothing
    assert len(rig.restarts()) == 2 and rig.alerts() == []
    rig.run(3.6)                                      # still stuck after the grace: alert
    alerts = rig.alerts()
    assert any(a.startswith(f"swarph board cards say 729 --as lab-ovh --to {CELL}") for a in alerts), alerts
    assert any(a.startswith("swarph mesh send drop-on-meta-edge --as lab-ovh") for a in alerts), alerts
    assert any("reader alive, nothing consumed" in a and "after one allowlisted wake-unit restart" in a
               for a in alerts)
    n_alerts = len(alerts)
    for h in (4, 5, 6, 8, 9):                         # held until REALERT; never a second restart
        rig.run(h)
    assert len(rig.restarts()) == 2
    assert len(rig.alerts()) == n_alerts
    rig.run(3.6 + 6.01)                               # REALERT_SECONDS later: alert again, no restart
    assert len(rig.alerts()) == 2 * n_alerts and len(rig.restarts()) == 2
    assert "unread-outage gpt-ops n=5: restart" in capsys.readouterr().out


def test_a_drain_ends_the_outage_and_the_next_outage_gets_one_new_restart(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, allow={"cells": {CELL: [UNIT]}})
    _flat_for(rig, [0, 3.1, 3.7])
    assert len(rig.restarts()) == 1 and rig.alerts()
    rig.counts[CELL] = 4
    rig.run(4)                                        # consumption: outage over
    assert "outage" not in rig.state()[CELL]["unread"]
    _flat_for(rig, [4.5, 7.6], n=4)
    assert len(rig.restarts()) == 2, "a new outage gets its own single restart"


def test_no_allowlisted_unit_alerts_at_once_without_any_restart(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)                  # no allowlist file at all
    _flat_for(rig, [0, 3.1])
    assert rig.restarts() == []
    assert rig.alerts()


# -- allowlist refusals ---------------------------------------------------------------

@pytest.mark.parametrize("units", [
    ["swarph-monitor@lab-ovh.service"],               # another cell's unit
    ["swarph-monitor@*.service"],                     # wildcard
    ["swarph-monitor@gpt-ops*.service"],              # wildcard that names the cell
    ["*@gpt-ops.service"],                            # wildcard with the cell name bounded
    ["../gpt-ops.service"],                           # a path
    ["gpt-ops.socket"],                               # not a service or timer
    ["--system gpt-ops.service"],                     # smuggled flag
])
def test_allowlist_refuses_units_that_are_not_the_cells_own(tmp_path, monkeypatch, capsys, units):
    rig = Rig(tmp_path, monkeypatch, allow={"cells": {CELL: units}})
    _flat_for(rig, [0, 3.1])
    assert rig.restarts() == []
    assert "refused" in capsys.readouterr().err
    assert rig.alerts(), "refused units leave the alert path"


@pytest.mark.parametrize("mode", [0o620, 0o602])
def test_a_group_or_other_writable_allowlist_allows_nothing(tmp_path, monkeypatch, capsys, mode):
    rig = Rig(tmp_path, monkeypatch)
    rig.write_allow({"cells": {CELL: [UNIT]}}, mode=mode)
    _flat_for(rig, [0, 3.1])
    assert rig.restarts() == []
    assert "writable by group or other" in capsys.readouterr().err


def test_a_pattern_cell_key_selects_no_cell(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, allow={"cells": {"gpt-*": ["swarph-monitor@gpt-*.service"],
                                                         "*": [UNIT]}})
    allowed, refused = w.load_restart_allowlist(rig.allow_path)
    assert allowed == {"gpt-*": [], "*": []} and len(refused) == 2
    _flat_for(rig, [0, 3.1])
    assert rig.restarts() == [], "keys match cell names exactly"
    assert rig.alerts()


def test_a_drain_to_zero_clears_the_open_outage(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    _flat_for(rig, [0, 3.1])
    assert rig.state()[CELL]["unread"].get("outage") is True
    rig.counts[CELL] = 0
    rig.run(3.2)
    u = rig.state()[CELL]["unread"]
    assert not u.get("outage") and "alerted_at" not in u and "since" not in u


def test_only_systemctl_user_restart_is_ever_issued(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, allow={"cells": {CELL: [UNIT]}})
    _flat_for(rig, [0, 3.1, 3.7, 10, 20])
    for a in rig.argv():
        assert not a.startswith(("tmux", "kill", "pkill")), a
        if a.startswith("systemctl"):
            assert a == f"systemctl --user restart {UNIT}", a


# -- dry run ------------------------------------------------------------------------------

def test_dry_run_prints_the_restart_and_does_not_run_it(tmp_path, monkeypatch, capsys):
    rig = Rig(tmp_path, monkeypatch, allow={"cells": {CELL: [UNIT]}})
    _flat_for(rig, [0])
    rig.run(3.1, "--dry-run")
    out = capsys.readouterr().out
    assert f"unread-stuck {CELL}: would restart: systemctl --user restart {UNIT}" in out
    assert rig.restarts() == [] and rig.alerts() == []
    u = rig.state()[CELL]["unread"]
    assert "restarted_at" not in u and not u.get("outage")
    rig.run(3.2)                                      # the real pass still gets its one restart
    assert rig.restarts() == [f"systemctl --user restart {UNIT}"]


# -- retired lanes -------------------------------------------------------------------------

def test_retired_lanes_raise_no_alert_on_any_leg(tmp_path, monkeypatch, capsys):
    retired = ("copilot", "cursor-lin", "grok-researcher")
    rig = Rig(tmp_path, monkeypatch, cells=retired + (CELL,), watched=(CELL,),
              allow={"cells": {"cursor-lin": ["swarph-monitor@cursor-lin.service"]}})
    for c in retired:
        rig.counts[c] = 7
    for h in (0, 0.5, 3.1, 3.7, 10):
        rig.run(h)
    out = capsys.readouterr().out
    for c in retired:
        assert c not in out
        assert not any(c in a for a in rig.argv()), rig.argv()
    assert [p for p, _ in rig.count_calls if p in retired] == []


def test_is_retired_patterns():
    assert all(w.is_retired(n) for n in ("copilot", "cursor-lin", "cursor-win", "grok-researcher"))
    assert not any(w.is_retired(n) for n in ("gpt-ops", "copilot-x", "lab-ovh", "sec-daybreak"))


# -- the stuck cell is this unit's own identity ------------------------------------------------

def test_own_identity_without_an_escalation_peer_is_not_marked_alerted(tmp_path, monkeypatch, capsys):
    rig = Rig(tmp_path, monkeypatch, cells=("lab-ovh",), watched=("lab-ovh",), escalate="", sender="lab-ovh")
    rig.args = ["--as", "lab-ovh", "--escalate", ""]
    rig.counts["lab-ovh"] = 2
    rig.run(0)
    rig.run(3.1)
    assert not rig.state()["lab-ovh"]["unread"].get("outage")
    assert "has no escalation peer" in capsys.readouterr().err
    assert not any("--to lab-ovh" in a for a in rig.argv()), "never a self-addressed post"


def test_the_shipped_example_allowlist_loads_cleanly(tmp_path, monkeypatch):
    src = Path(__file__).resolve().parents[1] / "deploy" / "wake-restart-allowlist.example.json"
    copy = tmp_path / "allow.json"
    copy.write_text(src.read_text())
    _allowlist_mode(copy, 0o600, monkeypatch)
    allowed, refused = w.load_restart_allowlist(copy)
    assert refused == []
    assert allowed == {CELL: [UNIT, WAKER], "sec-daybreak": []}



# -- #8059: duplicates and bounded cell names ----------------------------------------------

def test_a_duplicated_unit_line_gets_one_restart_per_outage(tmp_path, monkeypatch):
    # sec-daybreak's #8023 probe: the same valid unit listed twice in a 0600 file.
    rig = Rig(tmp_path, monkeypatch, allow={"cells": {CELL: [UNIT, WAKER, UNIT, WAKER, UNIT]}})
    assert w.load_restart_allowlist(rig.allow_path) == ({CELL: [UNIT, WAKER]}, [])
    _flat_for(rig, [0, 3.1, 3.2, 3.7])
    assert rig.restarts() == [f"systemctl --user restart {UNIT}", f"systemctl --user restart {WAKER}"]


@pytest.mark.parametrize("cell,unit,ok", [
    ("mistral", "swarph-monitor@mistral-probe.service", False),
    ("mistral", "swarph-codex-waker@mistralx.timer", False),
    # post 114724: the left bound is a known wake-unit prefix, never any '@' or '-'
    ("ops", "swarph-monitor@gpt-ops.service", False),
    ("ops", "swarph-monitor-gpt-ops.service", False),
    ("probe", "swarph-monitor@mistral-probe.service", False),
    ("mistral", "swarph-dreaming@mistral.service", False),
    ("mistral", "x-swarph-monitor@mistral.service", False),
    ("mistral", "codex-waker-mistral.timer", False),
    ("mistral", "mistral.service", False),
    ("mistral", "swarph-monitor@mistral.wake.service", False),
    ("mistral-probe", "swarph-monitor@mistral-probe.service", True),
    ("mistral", "swarph-monitor@mistral.service", True),
    ("mistral", "swarph-monitor-mistral.service", True),
    ("mistral", "swarph-monitor-go@mistral.service", True),
    ("mistral", "swarph-codex-waker@mistral.timer", True),
    ("mistral", "swarph-codex-outbox@mistral.timer", True),
])
def test_a_unit_is_a_known_prefix_plus_the_exact_cell_name(tmp_path, monkeypatch, cell, unit, ok):
    f = tmp_path / "allow.json"
    f.write_text(json.dumps({"cells": {cell: [unit]}}))
    _allowlist_mode(f, 0o600, monkeypatch)
    allowed, refused = w.load_restart_allowlist(f)
    assert (allowed == {cell: [unit]}) is ok and (refused == []) is ok, (allowed, refused)


@pytest.mark.parametrize("cell,other", [("mistral", "mistral-probe"), ("ops", CELL)])
def test_a_cell_listing_another_cells_unit_restarts_nothing(tmp_path, monkeypatch, capsys, cell, other):
    rig = Rig(tmp_path, monkeypatch, cells=(cell, other), watched=(cell,),
              allow={"cells": {cell: [f"swarph-monitor@{other}.service"]}})
    rig.counts[cell] = 3
    for h in (0, 3.1, 3.7):
        rig.run(h)
    assert rig.restarts() == []
    assert "refused" in capsys.readouterr().err


# -- one legacy peer name must not blind the whole watchdog ---------------------------------

LEGACY = "ABCDE123456789"                             # the shape of an old machine name


def _serve_peers(monkeypatch, rows):
    monkeypatch.setattr(w, "enabled_peer_names", REAL_PEERS)
    monkeypatch.setattr(w.urllib.request, "urlopen",
                        lambda req, timeout=None: io.BytesIO(json.dumps({"peers": rows}).encode()))


def test_a_legacy_peer_name_does_not_skip_the_pass(tmp_path, monkeypatch, capsys):
    rig = Rig(tmp_path, monkeypatch)
    _serve_peers(monkeypatch, [{"name": LEGACY, "enabled": 1}, {"name": CELL, "enabled": 1}])
    assert w.enabled_peer_names("http://gw.invalid", "") == {LEGACY, CELL}
    _flat_for(rig, [0, 3.1])
    assert "peers unreadable" not in capsys.readouterr().out
    assert rig.alerts(), "the pass runs and names the stuck cell"


@pytest.mark.parametrize("bad", [
    "", " ", f" {LEGACY}", f"{LEGACY} ", f"{LEGACY}\n", "ABCDE 123", "-ABCDE", "ABCDE-",
    "ABCDE_123", "Abcde123", "A", "A" * 65, None, 7,
])
def test_a_malformed_name_beside_a_legacy_name_still_skips_the_pass(tmp_path, monkeypatch, capsys, bad):
    rig = Rig(tmp_path, monkeypatch)
    _serve_peers(monkeypatch, [{"name": LEGACY}, {"name": CELL}, {"name": bad}])
    rig.run(0)
    assert "wake_watchdog: peers unreadable; pass skipped" in capsys.readouterr().out
    assert rig.count_calls == [] and not rig.state_path.exists()


# -- cells that run as their own Unix user: listed in the file, no local directory -----------

def test_listed_cells_without_a_state_directory_get_only_the_unread_leg(tmp_path, monkeypatch, capsys):
    rig = Rig(tmp_path, monkeypatch, cells=("lab-ovh",), watched=("lab-ovh",),
              allow={"cells": {CELL: [UNIT], "sec-daybreak": []}})
    monkeypatch.setattr(w, "enabled_peer_names", lambda *_: {"lab-ovh", CELL, "sec-daybreak"})
    rig.counts.update({CELL: 5, "sec-daybreak": 2})
    for h in (0, 3.1, 3.7):
        rig.run(h)
    assert rig.restarts() == [f"systemctl --user restart {UNIT}"], "an empty list restarts nothing"
    for cell in (CELL, "sec-daybreak"):
        assert any(f"--to {cell} " in a and "nothing consumed" in a for a in rig.alerts()), rig.argv()
    out = capsys.readouterr().out.splitlines()
    assert not any(line.startswith(("outage ", "writer-down ")) for line in out), out
    assert not any("DM wake is dead" in a for a in rig.argv()), "no local inbox, so no reader verdict"


def test_a_listed_cell_that_is_retired_or_not_an_enabled_peer_is_not_counted(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, cells=("lab-ovh",), watched=("lab-ovh",),
              allow={"cells": {"cursor-lin": [], "gone-cell": [], CELL: []}})
    monkeypatch.setattr(w, "enabled_peer_names", lambda *_: {"lab-ovh", "cursor-lin", CELL})
    rig.run(0)
    assert sorted(p for p, _ in rig.count_calls) == [CELL, "lab-ovh"]
