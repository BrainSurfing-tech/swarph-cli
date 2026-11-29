#!/usr/bin/env python3
"""Checks for release.sh (card #1065).

The version a running importer loaded is read from that process's own image
(the swarph_cli-X.Y.Z.dist-info path it mapped at import). Nothing here asks
the installer what it last wrote.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

DIST_INFO = re.compile(rb"swarph_cli-(\d+\.\d+\.\d+)\.dist-info")
# card #1301: /proc btime is a whole second, so a restart in the same second
# as the cutoff can read up to 1s early. The check still fails a process
# that started earlier than that.
_START_SKEW_S = 1.0
VERSION_LINE = {
    "pyproject": re.compile(r'^version = "[^"]+"', re.M),
    "init": re.compile(r'^__version__ = "[^"]+"', re.M),
    "plugin": re.compile(r'"version": "[^"]+"'),
}


def versions_in_image(blob: bytes) -> set[str]:
    return {m.decode() for m in DIST_INFO.findall(blob)}


def installed_record_mtime(version: str, record: str | None = None) -> float:
    """mtime of the installed dist-info RECORD for this version.

    That file is written by pip at the install, which is the moment the
    restart check should measure from. ``record`` is a test path."""
    from pathlib import Path

    if record:
        path = Path(record)
    else:
        import importlib.util
        spec = importlib.util.find_spec("swarph_cli")
        if spec is None or not spec.origin:
            raise SystemExit("release: swarph_cli is not installed")
        site = Path(spec.origin).resolve().parent.parent
        path = site / f"swarph_cli-{version}.dist-info" / "RECORD"
    if not path.is_file():
        raise SystemExit(f"release: no dist-info RECORD at {path}")
    return path.stat().st_mtime


def start_epoch_from_stat(stat_text: str, btime: float, clk_tck: float) -> float:
    """Field 22 of /proc/pid/stat, after the comm field which may contain spaces."""
    rparen = stat_text.rfind(")")
    if rparen < 0:
        raise ValueError("stat has no comm field")
    fields = stat_text[rparen + 2:].split()
    ticks = int(fields[19])  # field 22; field 3 is fields[0]
    return btime + ticks / clk_tck


def approval_at_head(reviews: list[dict], head: str) -> bool:
    """True only when some reviewer's latest non-comment review is APPROVED on this head."""
    latest: dict[str, dict] = {}
    ordered = sorted(reviews, key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0))
    for review in ordered:
        if (review.get("state") or "").upper() == "COMMENTED":
            continue
        login = ((review.get("user") or {}).get("login")) or ""
        latest[login] = review
    return any(
        (review.get("state") or "").upper() == "APPROVED" and review.get("commit_id") == head
        for review in latest.values()
    )


def bump_text(kind: str, version: str, text: str) -> str:
    pattern = VERSION_LINE[kind]
    replacement = {
        "pyproject": f'version = "{version}"',
        "init": f'__version__ = "{version}"',
        "plugin": f'"version": "{version}"',
    }[kind]
    new, n = pattern.subn(replacement, text, count=1)
    if n != 1:
        raise SystemExit(f"release: {kind} has no version field to bump")
    return new


def verify_process(start: float, install_epoch: float, image: bytes, expected: str, pid: str) -> None:
    """Fail if the process started before the install, or its loaded version is not expected."""
    verify_until_loaded(
        start, install_epoch, expected, pid, lambda: image, wait_s=0, sleep_s=0,
    )


def verify_until_loaded(
    start: float,
    install_epoch: float,
    expected: str,
    pid: str,
    read_image,
    wait_s: float = 15.0,
    sleep_s: float = 2.0,
    sleep=None,
    monotonic=None,
) -> None:
    """Re-read the process image while it has no version yet.

    A wrong version fails immediately. An empty image is the settle window
    right after restart, so it is retried until wait_s elapses.
    """
    if sleep is None:
        sleep = time.sleep
    if monotonic is None:
        monotonic = time.monotonic
    if start < install_epoch - _START_SKEW_S:
        raise SystemExit(
            f"FAIL pid {pid} started at {start:.3f} before the install at {install_epoch:.3f}"
        )
    deadline = monotonic() + wait_s
    while True:
        found = versions_in_image(read_image())
        if found == {expected}:
            return
        if found:
            shown = ", ".join(sorted(found))
            raise SystemExit(
                f"FAIL pid {pid} loaded __version__ {shown} from the process image, wanted {expected}"
            )
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise SystemExit(
                f"FAIL pid {pid} loaded __version__ none from the process image, wanted {expected}"
            )
        sleep(min(sleep_s, remaining))


def script_imports_swarph_cli(argv: list[str], read_text) -> bool:
    """True when this process's entry script imports swarph_cli."""
    if "-m" in argv:
        module = argv[argv.index("-m") + 1] if argv.index("-m") + 1 < len(argv) else ""
        if module == "swarph_cli" or module.startswith("swarph_cli."):
            return True
    for arg in argv:
        if not (arg.endswith(".py") or arg.endswith("/swarph") or os.path.basename(arg) == "swarph"):
            continue
        try:
            text = read_text(arg)
        except OSError:
            continue
        if "import swarph_cli" in text or "from swarph_cli" in text:
            return True
    return False


def discover_units(list_running, main_pid, cmdline, read_text, pid_uid=None, own_uid=None, skipped=None) -> list[str]:
    """Units whose running process imports swarph_cli AND runs as the installing user.

    release.sh installs with `pip install --user` as the user running it, so only that
    user's processes can load the new code. A unit running as another user (card #20's
    proxy-opencode units load /opt/swarph-proxy, a root-owned venv with its own install
    step) would be restarted onto unchanged code and then fail the version check. When
    pid_uid and own_uid are given, such units are left out and named in `skipped`.
    """
    found = []
    for unit in list_running():
        pid = main_pid(unit)
        if not pid or pid == "0":
            continue
        argv = cmdline(pid)
        if not script_imports_swarph_cli(argv, read_text):
            continue
        if pid_uid is not None and own_uid is not None:
            uid = pid_uid(pid)
            if uid != own_uid:
                if skipped is not None:
                    skipped.append((unit, uid))
                continue
        found.append(unit)
    return found


def _running_swarph_units() -> list[str]:
    out = subprocess.run(
        ["systemctl", "list-units", "--type=service", "--state=running", "--no-legend", "swarph*"],
        text=True, capture_output=True,
    )
    units = []
    for line in out.stdout.splitlines():
        name = line.split()[0] if line.split() else ""
        if name.endswith(".service"):
            units.append(name)
    return units


def _main_pid(unit: str) -> str:
    out = subprocess.run(
        ["systemctl", "show", "-p", "MainPID", "--value", unit],
        text=True, capture_output=True,
    )
    return out.stdout.strip()


def _cmdline(pid: str) -> list[str]:
    raw = open(f"/proc/{pid}/cmdline", "rb").read()
    return [part.decode(errors="replace") for part in raw.split(b"\0") if part]


def _read_text(path: str) -> str:
    return open(path, encoding="utf-8", errors="replace").read()


def _pid_uid(pid: str) -> int | None:
    """Real uid of a process, from /proc/<pid>/status (readable for every pid)."""
    try:
        for line in open(f"/proc/{pid}/status", encoding="utf-8", errors="replace"):
            if line.startswith("Uid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _cmd_discover() -> int:
    skipped: list[tuple[str, int | None]] = []
    for unit in discover_units(_running_swarph_units, _main_pid, _cmdline, _read_text,
                               pid_uid=_pid_uid, own_uid=os.getuid(), skipped=skipped):
        print(unit)
    for unit, uid in skipped:
        print(f"release: not restarting {unit}: it runs as uid {uid}, not the installing uid {os.getuid()}; "
              "a pip --user install cannot change its code", file=sys.stderr)
    return 0


def _read_proc_image(pid: str) -> bytes:
    chunks = []
    maps = open(f"/proc/{pid}/maps", encoding="utf-8", errors="replace").read().splitlines()
    mem = os.open(f"/proc/{pid}/mem", os.O_RDONLY)
    try:
        for line in maps:
            parts = line.split()
            if len(parts) < 2 or "r" not in parts[1]:
                continue
            start_s, end_s = parts[0].split("-")
            start, end = int(start_s, 16), int(end_s, 16)
            size = end - start
            if size <= 0 or size > 16 * 1024 * 1024:
                continue
            try:
                os.lseek(mem, start, os.SEEK_SET)
                chunks.append(os.read(mem, size))
            except OSError:
                continue
    finally:
        os.close(mem)
    return b"".join(chunks)


def _cmd_verify(args: argparse.Namespace) -> int:
    if os.environ.get("RELEASE_START_EPOCH"):
        start = float(os.environ["RELEASE_START_EPOCH"])
    else:
        stat = open(f"/proc/{args.pid}/stat", encoding="utf-8", errors="replace").read()
        btime = float(os.environ.get("RELEASE_BTIME", "0"))
        if not os.environ.get("RELEASE_BTIME"):
            for line in open("/proc/stat", encoding="utf-8"):
                if line.startswith("btime "):
                    btime = float(line.split()[1])
                    break
        clk = float(os.environ.get("RELEASE_CLK_TCK", str(os.sysconf("SC_CLK_TCK"))))
        start = start_epoch_from_stat(stat, btime, clk)
    def read_image() -> bytes:
        if os.environ.get("RELEASE_IMAGE"):
            return open(os.environ["RELEASE_IMAGE"], "rb").read()
        return _read_proc_image(args.pid)

    wait_s = float(os.environ.get("RELEASE_VERIFY_WAIT", "15"))
    sleep_s = float(os.environ.get("RELEASE_VERIFY_SLEEP", "2"))
    verify_until_loaded(
        start, float(args.install_epoch), args.expected, str(args.pid),
        read_image, wait_s=wait_s, sleep_s=sleep_s,
    )
    print(f"ok pid {args.pid} started after the install and loaded {args.expected}")
    return 0


_RELEASE_ALLOWLIST = Path("/etc/swarph-release/units.allow")
_RELEASE_TRUSTED_UID = 0
_RELEASE_UNIT = re.compile(r"swarph-(?:monitor|proxy)(?:-[a-z0-9-]+|@[a-z0-9-]+)?\.service")
_RELEASE_VERSION = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}")
_RELEASE_PROC = Path("/proc")
_RELEASE_SCAN_BYTES = 64 * 1024 * 1024
_RELEASE_POLL_S = 2
_RELEASE_MARKER = re.compile(rb"swarph_cli-([0-9]{1,9}(?:\.[0-9]{1,9}){2})\.dist-info")


class _ReleaseRefusal(Exception):
    """Only fixed, caller-safe reasons may cross the privileged boundary."""


def _release_uid(unit: str) -> int | None:
    path = _RELEASE_ALLOWLIST
    for directory in (path.parent.parent, path.parent):
        info = directory.lstat()
        if info.st_uid != _RELEASE_TRUSTED_UID or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
            raise ValueError("unsafe allowlist directory")
    info = path.lstat()
    if (info.st_uid != _RELEASE_TRUSTED_UID or info.st_mode & 0o022
            or not stat.S_ISREG(info.st_mode) or info.st_size > 16384):
        raise ValueError("unsafe allowlist")
    allowed = {}
    for line in path.read_text(encoding="ascii").splitlines():
        args = line.partition("#")[0].split()
        if not args:
            continue
        if (len(args) != 2 or not _RELEASE_UNIT.fullmatch(args[0]) or args[0] in allowed
                or not re.fullmatch(r"[1-9][0-9]{0,9}", args[1])):
            raise ValueError("invalid allowlist")
        allowed[args[0]] = int(args[1])
    return allowed.get(unit)


def _release_systemctl(*args: str) -> str:
    result = subprocess.run(
        ["/usr/bin/systemctl", "--system", *args], env={}, cwd="/",
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", timeout=15 if args[0] == "show" else None, check=True,
    )
    return result.stdout


def _release_unit_state(unit: str) -> tuple[str, str]:
    output = _release_systemctl(
        "show", "-p", "Id", "-p", "LoadState", "-p", "MainPID", "-p", "ControlGroup", "--", unit,
    )
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if fields.get("Id") != unit or fields.get("LoadState") != "loaded":
        raise ValueError("unit not loaded")
    return fields.get("MainPID", ""), fields.get("ControlGroup", "")


def _release_proc_text(proc: int, name: str, limit: int) -> str:
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=proc), "rb") as src:
        raw = src.read(limit + 1)
    if len(raw) > limit:
        raise _ReleaseRefusal("process metadata exceeds limit")
    return raw.decode("ascii", errors="replace")


def _release_start(proc: int, uid: int, group: str) -> int:
    status = _release_proc_text(proc, "status", 16384)
    uids = next((line.split()[1:] for line in status.splitlines() if line.startswith("Uid:")), [])
    if uids != [str(uid)] * 4:
        raise _ReleaseRefusal("process uid mismatch")
    cgroups = _release_proc_text(proc, "cgroup", 16384).splitlines()
    if not any(line == f"0::{group}" or line.partition(":")[2] == f"name=systemd:{group}"
               for line in cgroups):
        raise _ReleaseRefusal("process outside unit cgroup")
    stat_text = _release_proc_text(proc, "stat", 4096)
    return int(stat_text[stat_text.rindex(")") + 2:].split()[19])


def _release_scan(proc: int, mem: int, expected: bytes, deadline: float) -> bool:
    maps = _release_proc_text(proc, "maps", 512 * 1024)
    remaining = _RELEASE_SCAN_BYTES
    found = False
    for line in maps.splitlines():
        extent, perms, *_ = line.split()
        if not perms.startswith("r"):
            continue
        begin, end = (int(x, 16) for x in extent.split("-"))
        end = min(end, begin + 16 * 1024 * 1024)
        tail = b""
        while begin < end and remaining:
            if time.monotonic() >= deadline:
                raise _ReleaseRefusal("scan timed out")
            size = min(end - begin, remaining, 256 * 1024)
            remaining -= size
            try:
                data = os.pread(mem, size, begin)
            except (OSError, OverflowError):
                break
            if not data:
                break
            window = tail + data
            for match in _RELEASE_MARKER.finditer(window):
                if match[1] != expected:
                    raise _ReleaseRefusal("unexpected version marker")
                found = True
            tail = window[-64:]
            begin += len(data)
        if not remaining:
            break
    return found


def _release_verify(unit: str, state: tuple[str, str], uid: int, version: str, epoch: float) -> None:
    pid, group = state
    if not re.fullmatch(r"[1-9][0-9]{0,9}", pid) or pid == "1":
        raise _ReleaseRefusal("unit has no MainPID")
    if not group.startswith("/") or not group.endswith(f"/{unit}"):
        raise _ReleaseRefusal("unit has no service cgroup")
    # Keep the proc directory open: relative opens refer to its original task,
    # even if the numeric PID is recycled while we verify.
    path = _RELEASE_PROC / pid
    proc = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        ticks = _release_start(proc, uid, group)
        identity = os.fstat(proc)
        boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        if boot + ticks / os.sysconf("SC_CLK_TCK") < epoch:
            raise _ReleaseRefusal("process started before install")
        deadline = time.monotonic() + 15
        for attempt in range(3):
            if _release_start(proc, uid, group) != ticks:
                raise _ReleaseRefusal("process changed")
            mem = os.open("mem", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=proc)
            try:
                if _release_start(proc, uid, group) != ticks:
                    raise _ReleaseRefusal("process changed")
                found = _release_scan(proc, mem, version.encode("ascii"), deadline)
            finally:
                os.close(mem)
            if (_release_unit_state(unit) != state
                    or not os.path.samestat(identity, path.lstat())
                    or _release_start(proc, uid, group) != ticks):
                raise _ReleaseRefusal("process changed")
            if found:
                return
            if attempt < 2:
                time.sleep(_RELEASE_POLL_S)
        raise _ReleaseRefusal("version marker not observed")
    finally:
        os.close(proc)


def _root_release(argv: list[str]) -> int:
    if not ((len(argv) == 2 and argv[0] == "restart") or
            (len(argv) == 4 and argv[0] == "verify")) or not _RELEASE_UNIT.fullmatch(argv[1]):
        print("FAIL invalid arguments")
        return 2
    command, unit, *args = argv
    if command == "verify":
        version, timestamp = args
        if (not _RELEASE_VERSION.fullmatch(version) or len(timestamp) > 32
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", timestamp)):
            print("FAIL invalid arguments")
            return 2
        epoch = float(timestamp)
        if not math.isfinite(epoch) or epoch <= 0:
            print("FAIL invalid arguments")
            return 2
    try:
        uid = _release_uid(unit)
    except (OSError, ValueError):
        print("FAIL invalid allowlist")
        return 2
    if uid is None:
        print("FAIL unit not allowed")
        return 2
    try:
        state = _release_unit_state(unit)
        if command == "restart":
            _release_systemctl("restart", "--", unit)
        else:
            _release_verify(unit, state, uid, version, epoch)
    except _ReleaseRefusal as exc:
        print(f"FAIL {exc}")
        return 1
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        print("FAIL unit or process unavailable")
        return 2
    print("PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["root-release"]:
        return _root_release(argv[1:])
    p = argparse.ArgumentParser(prog="release_check")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("approval-at-head")
    a.add_argument("--head", required=True)

    b = sub.add_parser("bump")
    b.add_argument("--kind", required=True, choices=sorted(VERSION_LINE))
    b.add_argument("--version", required=True)
    b.add_argument("path")

    v = sub.add_parser("verify")
    v.add_argument("--pid", required=True)
    v.add_argument("--expected", required=True)
    v.add_argument("--install-epoch", required=True)

    sub.add_parser("discover")

    r = sub.add_parser("record-mtime")
    r.add_argument("--version", required=True)
    r.add_argument("--record", default=None)

    args = p.parse_args(argv)
    if args.cmd == "approval-at-head":
        reviews = json.load(sys.stdin)
        if approval_at_head(reviews, args.head):
            return 0
        print(f"no APPROVED review at head {args.head}", file=sys.stderr)
        return 2
    if args.cmd == "discover":
        return _cmd_discover()
    if args.cmd == "bump":
        path = args.path
        text = open(path, encoding="utf-8").read()
        open(path, "w", encoding="utf-8").write(bump_text(args.kind, args.version, text))
        return 0
    if args.cmd == "verify":
        return _cmd_verify(args)
    if args.cmd == "record-mtime":
        print(f"{installed_record_mtime(args.version, args.record):.3f}")
        return 0
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
