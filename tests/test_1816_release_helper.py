"""The root release helper, with synthetic systemd and procfs only."""

import importlib.util
from importlib.machinery import SourceFileLoader
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("release_check_1816", ROOT / "scripts/release_check.py")
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)
UNIT = "swarph-monitor@example.service"
GROUP = f"/system.slice/{UNIT}"
FIXTURE_VERSION = "7.7.7"
MARKER = b"fixture-private-bytes" + f"swarph_cli-{FIXTURE_VERSION}.dist-info".encode()
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="systemd and procfs contract")


def test_only_allowlisted_loaded_unit_reaches_restart(host, capsys):
    _, config = host
    assert check.main(["root-release", "restart", "swarph-monitor@unlisted.service"]) == 2
    assert config["calls"] == []
    assert check.main(["root-release", "restart", UNIT]) == 0
    assert config["calls"] == ["show", "restart"]
    assert capsys.readouterr().out.splitlines()[-1] == "PASS"


@pytest.fixture
def host(monkeypatch, tmp_path):
    allowlist = tmp_path / "trusted" / "units.allow"
    allowlist.parent.mkdir(mode=0o700)
    allowlist.write_text(f"{UNIT} 1000\n")
    allowlist.chmod(0o600)
    monkeypatch.setattr(check, "_RELEASE_ALLOWLIST", allowlist)
    monkeypatch.setattr(check, "_RELEASE_TRUSTED_UID", allowlist.stat().st_uid)
    proc = tmp_path / "proc"
    sample = proc / "52"
    sample.mkdir(parents=True)
    monkeypatch.setattr(check, "_RELEASE_PROC", proc, raising=False)
    ticks = int((time.clock_gettime(time.CLOCK_BOOTTIME) - 2) * os.sysconf("SC_CLK_TCK"))
    (sample / "stat").write_text("52 (fixture) S " + "0 " * 18 + f"{ticks}\n")
    (sample / "status").write_text("Uid:\t1000\t1000\t1000\t1000\n")
    (sample / "cgroup").write_text(f"0::{GROUP}\n")
    (sample / "maps").write_text(f"0-{len(MARKER):x} rw-p 0 00:00 0\n")
    (sample / "mem").write_bytes(MARKER)
    settings = {"pids": ["52", "52"], "calls": [], "loaded": "loaded"}

    def systemd(argv, **kwargs):
        assert kwargs["env"] == {} and kwargs["cwd"] == "/"
        assert argv[:2] == ["/usr/bin/systemctl", "--system"]
        assert argv[-2:] == ["--", UNIT]
        settings["calls"].append(argv[2])
        if "show" in argv:
            pid = settings["pids"].pop(0)
            return subprocess.CompletedProcess(
                argv, 0, f"Id={UNIT}\nLoadState={settings['loaded']}\nMainPID={pid}\nControlGroup={GROUP}\n"
            )
        assert argv == ["/usr/bin/systemctl", "--system", "restart", "--", UNIT]
        return subprocess.CompletedProcess(argv, 0, "not printed")

    monkeypatch.setattr(check.subprocess, "run", systemd)
    return sample, settings


def verify(unit=UNIT, version=FIXTURE_VERSION, epoch=None):
    return check.main(["root-release", "verify", unit, version, epoch or str(time.time() - 10)])


def test_verify_scans_only_unit_mainpid_and_ignores_release_fixture_env(host, monkeypatch, capsys):
    _, config = host
    monkeypatch.setenv("RELEASE_IMAGE", "/not/the/process")
    monkeypatch.setenv("RELEASE_START_EPOCH", "0")
    monkeypatch.setenv("RELEASE_BTIME", "0")
    assert verify() == 0
    assert config["calls"] == ["show", "show"]
    assert capsys.readouterr().out == "PASS\n"


@pytest.mark.parametrize("change", ["uid", "cgroup", "old start", "replacement pid", "unrelated pid", "wrong version"])
def test_verify_refuses_wrong_process_or_marker_without_leaking_data(host, monkeypatch, capsys, change):
    sample, config = host
    epoch = None
    memory_opens = []
    open_at = os.open

    def observe(path, flags, *args, **kwargs):
        if path == "mem":
            memory_opens.append(path)
        return open_at(path, flags, *args, **kwargs)

    monkeypatch.setattr(check.os, "open", observe)
    if change == "uid":
        (sample / "status").write_text("Uid:\t1000\t0\t1000\t1000\n")
    if change == "cgroup":
        (sample / "cgroup").write_text("0::/system.slice/other.service\n")
    if change == "old start":
        epoch = str(time.time() - 0.1)
    if change == "replacement pid":
        config["pids"][-1] = "53"
    if change == "unrelated pid":
        config["pids"][0] = "123"
    assert verify(version="9.9.9" if change == "wrong version" else FIXTURE_VERSION, epoch=epoch) != 0
    out = capsys.readouterr().out
    assert out.startswith("FAIL ") and out.count("\n") == 1
    assert "fixture-private" not in out and "swarph_cli-" not in out and FIXTURE_VERSION not in out
    if change in ("uid", "cgroup", "old start", "unrelated pid"):
        assert config["calls"] == ["show"]
        assert memory_opens == []


def test_allowlisted_but_unknown_unit_is_not_restarted(host, capsys):
    _, config = host
    config["loaded"] = "not-found"
    assert check.main(["root-release", "restart", UNIT]) == 2
    assert config["calls"] == ["show"]
    assert capsys.readouterr().out.startswith("FAIL ")


@pytest.mark.parametrize("argv", [
    ["restart", "swarph-monitor.service sshd.service"], ["restart", "--now"],
    ["restart", "../swarph-monitor.service"], ["restart", UNIT, UNIT],
    ["restart", UNIT, "extra"], ["verify", "52", FIXTURE_VERSION, "5"],
    ["verify", UNIT, "0.89", "5"], ["verify", UNIT, FIXTURE_VERSION, "NaN"],
    ["verify", UNIT, FIXTURE_VERSION, "-10"], ["anything", UNIT], [],
])
def test_malformed_arguments_never_reach_systemd(argv, host, capsys):
    _, config = host
    assert check.main(["root-release", *argv]) == 2
    assert config["calls"] == []
    assert capsys.readouterr().out == "FAIL invalid arguments\n"


def test_same_numeric_pid_replaced_mid_scan_is_refused(host, monkeypatch, capsys):
    sample, config = host
    original = os.pread

    def recycle(fd, size, offset):
        sample.rename(sample.with_name("exited"))
        sample.mkdir()
        return original(fd, size, offset)

    monkeypatch.setattr(check.os, "pread", recycle)
    assert verify() == 1
    assert config["calls"] == ["show", "show"]
    assert capsys.readouterr().out == "FAIL process changed\n"


def test_missing_marker_cannot_make_scan_exceed_its_read_budget(host, monkeypatch, capsys):
    _, config = host
    config["pids"] = ["52"] * 4
    monkeypatch.setattr(check, "_RELEASE_SCAN_BYTES", 4)
    monkeypatch.setattr(check, "_RELEASE_POLL_S", 0)
    original = os.pread
    reads = []

    def observe(fd, size, offset):
        reads.append(size)
        return original(fd, size, offset)

    monkeypatch.setattr(check.os, "pread", observe)
    assert verify() == 1
    assert reads == [4, 4, 4]
    assert capsys.readouterr().out == "FAIL version marker not observed\n"


@pytest.mark.parametrize("file_type,uid,mode", [
    (stat.S_IFREG, 0, 0o644), (stat.S_IFREG, 1000, 0o644),
    (stat.S_IFREG, 0, 0o664), (stat.S_IFLNK, 0, 0o644),
])
def test_launcher_uses_only_fixed_root_copy_in_isolated_python(monkeypatch, capsys, file_type, uid, mode):
    loader = SourceFileLoader("release_launcher_1816", str(ROOT / "deploy/swarph-release"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    launcher = importlib.util.module_from_spec(spec)
    loader.exec_module(launcher)
    def metadata(path):
        if path == launcher.COPY:
            return SimpleNamespace(st_uid=uid, st_mode=file_type | mode)
        return SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)

    class ExecAttempt(Exception):
        pass

    def launch(path, argv, env):
        assert path == "/usr/bin/python3" and env == {}
        assert argv == [path, "-I", "-S", "/usr/local/lib/swarph-release/release_check.py",
                        "root-release", "verify", UNIT, FIXTURE_VERSION, "123"]
        raise ExecAttempt

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(launcher.os, "geteuid", lambda: 0)
    monkeypatch.setattr(launcher.os, "chdir", lambda path: path == "/")
    monkeypatch.setattr(launcher.os, "execve", launch)
    monkeypatch.setattr(launcher.sys, "argv", ["swarph-release", "verify", UNIT, FIXTURE_VERSION, "123"])
    monkeypatch.setenv("RELEASE_IMAGE", "/synthetic/not-used")
    if (file_type, uid, mode) == (stat.S_IFREG, 0, 0o644):
        with pytest.raises(ExecAttempt):
            launcher.main()
    else:
        assert launcher.main() == 2
        assert capsys.readouterr().out == "FAIL frozen verifier unavailable or unsafe\n"


@pytest.mark.parametrize("installed", [False, True])
def test_release_helper_selection_only_uses_legacy_when_absent(tmp_path, installed):
    helper = tmp_path / "frozen-helper"
    if installed:
        helper.touch()
    binds = tmp_path / "bin"
    binds.mkdir()
    log = tmp_path / "sudo.log"
    sudo = binds / "sudo"
    sudo.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    sudo.chmod(0o700)
    systemctl = binds / "systemctl"
    systemctl.write_text("#!/bin/sh\nprintf '52\\n'\n")
    systemctl.chmod(0o700)
    unit_file = tmp_path / "units"
    unit_file.write_text(f"{UNIT}\n")
    result = subprocess.run(
        ["bash", str(ROOT / "release.sh"), "--restart-only", FIXTURE_VERSION], capture_output=True, text=True,
        env={"PATH": f"{binds}:/usr/bin:/bin", "RELEASE_INSTALL_EPOCH": "123.456",
             "RELEASE_UNITS_FILE": str(unit_file), "RELEASE_HELPER": str(helper)},
    )
    assert result.returncode == 0, result.stderr
    if installed:
        assert log.read_text().splitlines() == [f"-n {helper} restart {UNIT}",
                                                 f"-n {helper} verify {UNIT} {FIXTURE_VERSION} 123.456"]
    else:
        assert log.read_text().splitlines() == [f"-n systemctl restart {UNIT}",
                                                 f"-n python3 {ROOT}/scripts/release_check.py verify --pid 52 "
                                                 f"--expected {FIXTURE_VERSION} --install-epoch 123.456"]


def test_release_rejects_a_relative_helper_before_restarting(tmp_path):
    result = subprocess.run(
        ["bash", str(ROOT / "release.sh"), "--restart-only", FIXTURE_VERSION],
        env={"PATH": "/usr/bin:/bin", "RELEASE_INSTALL_EPOCH": "123.456",
             "RELEASE_UNITS_FILE": str(tmp_path / "absent-units"), "RELEASE_HELPER": "relative-helper"},
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "RELEASE_HELPER must be an absolute path" in result.stderr
