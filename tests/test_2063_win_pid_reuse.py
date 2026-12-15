"""Card #2063: on Windows a recycled pid made a dead monitor read as 'live_ours', so
`monitor status` was green and `monitor start` silently did nothing.

Found live by workstation-lc (DM 124751): after a reboot, pid 19368 from the old
monitor.pid belonged to SearchFilterHost.exe, and the drain heartbeat stayed frozen.
"""
from __future__ import annotations

import json
import time

import pytest

import swarph_cli.commands.mesh as mesh
import swarph_cli.commands.monitor as monitor


def _pidfile(tmp_path, **extra):
    rec = {"pid": 19368, "started_at": 1_000_000.0, "cmdline": None, "emits_heartbeat": True}
    rec.update(extra)
    p = tmp_path / "monitor.pid"
    p.write_text(json.dumps(rec), encoding="utf-8")
    return p


@pytest.fixture
def windows_like(monkeypatch):
    """A live pid with no /proc cmdline: the Windows shape."""
    monkeypatch.setattr(mesh, "_process_alive", lambda pid: True)
    monkeypatch.setattr(mesh, "_proc_cmdline", lambda pid: None)

    def set_created(state, at=None):
        monkeypatch.setattr(mesh, "_process_created_at", lambda pid: (state, at))
    return set_created


def test_recycled_pid_created_after_the_pidfile_is_foreign(tmp_path, windows_like):
    windows_like("ok", 1_000_000.0 + 8 * 3600)          # SearchFilterHost, created after the reboot
    assert mesh.pidfile_status(_pidfile(tmp_path))[0] == "foreign"


def test_our_own_process_created_before_the_pidfile_is_live_ours(tmp_path, windows_like):
    windows_like("ok", 1_000_000.0 - 1.5)                # created, then wrote the pidfile
    assert mesh.pidfile_status(_pidfile(tmp_path))[0] == "live_ours"


def test_within_tolerance_is_still_ours(tmp_path, windows_like):
    windows_like("ok", 1_000_000.0 + mesh._CREATED_AFTER_TOLERANCE_S - 0.1)
    assert mesh.pidfile_status(_pidfile(tmp_path))[0] == "live_ours"


def test_a_pid_we_may_not_open_keeps_the_old_answer(tmp_path, windows_like):
    """Plan-review #9340: a monitor run under another account (a SYSTEM scheduled task)
    is not openable from the user's session. Reading it as foreign would start a second
    writer on one cursor, worse than a missed restart."""
    windows_like("denied")
    assert mesh.pidfile_status(_pidfile(tmp_path))[0] == "live_ours"


def test_recorded_creation_time_matches_our_own_process(tmp_path, windows_like):
    windows_like("ok", 1_000_000.5)
    assert mesh.pidfile_status(_pidfile(tmp_path, created_at=1_000_000.5))[0] == "live_ours"


def test_recorded_creation_time_differs_on_a_recycled_pid(tmp_path, windows_like):
    windows_like("ok", 1_000_000.5 + 30)
    assert mesh.pidfile_status(_pidfile(tmp_path, created_at=1_000_000.5))[0] == "foreign"


def test_a_clock_step_cannot_make_our_monitor_foreign(tmp_path, windows_like):
    """Plan-review #9340 observation 2: the wall clock stepped back after creation, so
    started_at is earlier than the creation time. The recorded creation time decides."""
    windows_like("ok", 1_000_010.0)
    rec = _pidfile(tmp_path, started_at=1_000_000.0, created_at=1_000_010.0)
    assert mesh.pidfile_status(rec)[0] == "live_ours"


def test_write_pidfile_records_its_own_creation_time(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh, "_process_created_at", lambda pid: ("ok", 1_234.5))
    mesh.write_pidfile(tmp_path / "a.pid", self_name="x", sinks=[], poll_s=30)
    assert json.loads((tmp_path / "a.pid").read_text())["created_at"] == 1_234.5
    monkeypatch.setattr(mesh, "_process_created_at", lambda pid: ("unknown", None))
    mesh.write_pidfile(tmp_path / "b.pid", self_name="x", sinks=[], poll_s=30)
    assert "created_at" not in json.loads((tmp_path / "b.pid").read_text())


def test_undecidable_keeps_the_old_fallback(tmp_path, windows_like):
    windows_like("unknown")
    assert mesh.pidfile_status(_pidfile(tmp_path))[0] == "live_ours"
    windows_like("ok", 9e12)
    assert mesh.pidfile_status(_pidfile(tmp_path, started_at=None))[0] == "live_ours"


def test_a_recorded_cmdline_never_asks_for_creation_time(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh, "_process_alive", lambda pid: True)
    monkeypatch.setattr(mesh, "_proc_cmdline", lambda pid: "python -m swarph monitor start")
    monkeypatch.setattr(mesh, "_process_created_at", lambda pid: pytest.fail("not on the cmdline path"))
    assert mesh.pidfile_status(_pidfile(tmp_path, cmdline="python -m swarph monitor start"))[0] == "live_ours"


def test_filetime_conversion():
    assert mesh._filetime_to_epoch(0, 0) == pytest.approx(-11644473600.0)
    ticks = mesh._FILETIME_EPOCH_OFFSET + 1_765_000_000 * 10_000_000
    assert mesh._filetime_to_epoch(ticks >> 32, ticks & 0xFFFFFFFF) == pytest.approx(1_765_000_000.0)


def test_off_windows_creation_time_is_unknown():
    if mesh.sys.platform == "win32":
        pytest.skip("Windows answers for real")
    assert mesh._process_created_at(1) == ("unknown", None)


def test_monitor_start_no_longer_noops_on_a_recycled_pid(tmp_path, windows_like, monkeypatch):
    """The live_ours early return is gone for a recycled pid: start goes on to its next step."""
    windows_like("ok", 1_000_000.0 + 3600)
    status, _ = mesh.pidfile_status(_pidfile(tmp_path))
    assert status != "live_ours"


# ── monitor status: the drain heartbeat line ────────────────────────────────

def _info(tmp_path, *, hb_age=None, started_ago=10_000, emits=True, poll_s=30):
    now = 2_000_000.0
    if hb_age is not None:
        (tmp_path / "drain_heartbeat.json").write_text(json.dumps({"ts": now - hb_age}), encoding="utf-8")
    return {"state_dir": str(tmp_path), "emits_heartbeat": emits, "poll_s": poll_s,
            "started_at": now - started_ago}, now


def test_status_shows_a_fresh_heartbeat(tmp_path):
    info, now = _info(tmp_path, hb_age=12)
    line = monitor._drain_heartbeat_line(info, now)
    assert "age=12s" in line and "STALE" not in line


def test_status_says_stale_when_the_drain_froze(tmp_path):
    info, now = _info(tmp_path, hb_age=4000)
    line = monitor._drain_heartbeat_line(info, now)
    assert "STALE" in line and "age=4000s" in line


def test_status_missing_heartbeat_right_after_start_is_not_stale(tmp_path):
    info, now = _info(tmp_path, started_ago=5)
    assert "none yet" in monitor._drain_heartbeat_line(info, now)
    info, now = _info(tmp_path, started_ago=10_000)
    assert "STALE" in monitor._drain_heartbeat_line(info, now)


def test_status_says_nothing_for_a_writer_without_a_heartbeat(tmp_path):
    info, now = _info(tmp_path, hb_age=4000, emits=False)
    assert monitor._drain_heartbeat_line(info, now) is None


def test_status_threshold_follows_the_poll_interval(tmp_path):
    info, now = _info(tmp_path, hb_age=100, poll_s=60)
    threshold, _ = monitor._resolve_stale_after(None, 60)
    line = monitor._drain_heartbeat_line(info, now)
    assert f"threshold {threshold}s" in line and ("STALE" in line) == (100 > threshold)


# ── access denied: the handle-free fallback (plan-review #9344, workstation-lc's measurement) ──

def _spi_entry(pid, ticks, next_off):
    e = bytearray(96)
    e[0:4] = next_off.to_bytes(4, "little")
    e[32:40] = ticks.to_bytes(8, "little")
    e[80:88] = pid.to_bytes(8, "little")
    return bytes(e)


def test_spi_walk_finds_the_pid_and_its_create_time():
    buf = _spi_entry(4, 111, 96) + _spi_entry(19368, 222, 96) + _spi_entry(31720, 333, 0)
    assert mesh._spi_create_time(buf, 19368) == 222
    assert mesh._spi_create_time(buf, 31720) == 333
    assert mesh._spi_create_time(buf, 999) is None
    assert mesh._spi_create_time(buf[:50], 4) is None, "a truncated buffer is no answer"


def _win32_routes(monkeypatch, handle, no_handle):
    monkeypatch.setattr(mesh.sys, "platform", "win32")
    monkeypatch.setattr(mesh, "_windows_created_at", lambda pid: handle)
    monkeypatch.setattr(mesh, "_windows_created_at_no_handle", lambda pid: no_handle)


def test_denied_falls_back_to_the_handle_free_query(monkeypatch):
    _win32_routes(monkeypatch, ("denied", None), ("ok", 1_700_000_000.0))
    assert mesh._process_created_at(19368) == ("ok", 1_700_000_000.0)
    _win32_routes(monkeypatch, ("denied", None), ("unknown", None))
    assert mesh._process_created_at(19368) == ("denied", None), "both routes failed: still denied"
    _win32_routes(monkeypatch, ("ok", 5.0), ("ok", 9.0))
    assert mesh._process_created_at(1) == ("ok", 5.0), "the handle route answers first"


def test_reported_case_non_elevated_reads_foreign(tmp_path, monkeypatch):
    """SearchFilterHost.exe (SYSTEM) holds the recycled pid; OpenProcess is denied from a
    normal session; the system query still gives its creation time, after the reboot."""
    monkeypatch.setattr(mesh, "_process_alive", lambda pid: True)
    monkeypatch.setattr(mesh, "_proc_cmdline", lambda pid: None)
    _win32_routes(monkeypatch, ("denied", None), ("ok", 1_000_000.0 + 8 * 3600))
    assert mesh.pidfile_status(_pidfile(tmp_path))[0] == "foreign"
    assert mesh.pidfile_status(_pidfile(tmp_path, created_at=1_000_000.5))[0] == "foreign"


def test_a_monitor_run_as_system_still_reads_ours_through_the_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh, "_process_alive", lambda pid: True)
    monkeypatch.setattr(mesh, "_proc_cmdline", lambda pid: None)
    _win32_routes(monkeypatch, ("denied", None), ("ok", 1_000_000.5))
    assert mesh.pidfile_status(_pidfile(tmp_path, created_at=1_000_000.5))[0] == "live_ours"
