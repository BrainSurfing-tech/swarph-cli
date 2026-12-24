"""Card #2188. The sandbox resolver does not depend on the machine file.

On main the probe has no resolv bind. A machine whose file names another
server is what the sandbox asks, and the cover tests are red there.
"""
import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import egress_probe  # noqa: E402

# One connect from each red artifact, unchanged. Run 51482985158 and
# run 51490929367, both port 53 to 168.63.129.16.
_RED_TRACE_LINES = (
    'connect(3, {sa_family=AF_INET, sin_port=htons(53), sin_addr=inet_addr("168.63.129.16")}, 16) = -1 ENETUNREACH (Network is unreachable)\n',
)


def _dns_order(trace: str) -> list[str]:
    found = []
    for line in trace.splitlines():
        if "htons(53)" not in line:
            continue
        match = re.search(r'inet_addr\("([0-9.]+)"\)', line)
        if match:
            found.append(match.group(1))
    return found


def _bwrap_lookup(work: Path, resolv_text: str, *, cover: bool) -> str:
    """Strace a lookup. ``cover`` applies the probe's own resolv.conf last."""
    work.mkdir(parents=True, exist_ok=True)
    foreign = work / "machine-resolv.conf"
    foreign.write_text(resolv_text, encoding="utf-8")
    script = work / "look.py"
    script.write_text(
        "import socket\n"
        "try:\n"
        "    socket.getaddrinfo('must-not-resolve.example.invalid', 80)\n"
        "except OSError:\n"
        "    pass\n",
        encoding="utf-8")
    trace = work / "trace"
    if trace.exists():
        trace.unlink()
    extra = ["--ro-bind", str(foreign), "/etc/resolv.conf"]
    if cover:
        extra.extend(egress_probe._sandbox_resolv_bind(str(work)))
    cmd = [
        "bwrap", "--unshare-user", "--unshare-net", "--die-with-parent",
        "--ro-bind", "/", "/",
        "--bind", str(work), str(work),
        "--dev", "/dev", "--proc", "/proc",
        *extra,
        "strace", "-f", "-ttt", "-e", "trace=connect", "-s", "200",
        "-o", str(trace),
        sys.executable, str(script),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return trace.read_text(encoding="utf-8", errors="replace")


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_connect_order_is_the_nameserver_order(tmp_path):
    """What a resolv.conf names is the order of its port-53 connects."""
    text = (
        "nameserver 203.0.113.10\n"
        "nameserver 203.0.113.11\n"
        "nameserver 168.63.129.16\n"
    )
    order = _dns_order(_bwrap_lookup(tmp_path / "order", text, cover=False))
    assert order[:3] == ["203.0.113.10", "203.0.113.11", "168.63.129.16"]


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_machine_that_names_another_resolver_is_covered(tmp_path):
    text = (
        "nameserver 127.0.0.100\n"
        "nameserver 127.0.0.53\n"
        "nameserver 168.63.129.16\n"
    )
    bare = _dns_order(_bwrap_lookup(tmp_path / "bare", text, cover=False))
    assert "168.63.129.16" in bare
    covered = _dns_order(_bwrap_lookup(tmp_path / "covered", text, cover=True))
    assert covered
    assert set(covered) == {"127.0.0.53"}
    trace = "\n".join(
        'connect(3, {sa_family=AF_INET, sin_port=htons(53), '
        f'sin_addr=inet_addr("{ip}")}}, 16)'
        for ip in covered
    )
    assert egress_probe.violations(trace, set()) == []


def test_red_trace_line_is_still_listed():
    for line in _RED_TRACE_LINES:
        assert egress_probe.violations(line, set()) == ["connect 168.63.129.16"]
    listed = {"168.63.129.16"}
    assert egress_probe.violations(_RED_TRACE_LINES[0], listed) == []


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_run_script_binds_the_sandbox_resolv_conf(tmp_path, monkeypatch):
    copied = tmp_path / "sandbox-resolv.conf"
    wrapper = tmp_path / "bwrap"
    wrapper.write_text(
        "#!/bin/sh\n"
        "prev=\n"
        "for arg in \"$@\"; do\n"
        "  if [ \"$arg\" = /etc/resolv.conf ] && [ -f \"$prev\" ]; then\n"
        "    cp \"$prev\" \"$EGRESS_RESOLV_COPY\"\n"
        "  fi\n"
        "  prev=$arg\n"
        "done\n"
        "exec /usr/bin/bwrap \"$@\"\n",
        encoding="utf-8")
    wrapper.chmod(0o700)
    monkeypatch.setenv("EGRESS_PROBE_BWRAP", str(wrapper))
    monkeypatch.setenv("EGRESS_RESOLV_COPY", str(copied))
    source = (
        "import socket\n"
        "try:\n"
        "    socket.getaddrinfo('must-not-resolve.example.invalid', 80)\n"
        "except OSError:\n"
        "    pass\n"
    )
    code, found = egress_probe.run_script(source, set())
    assert code == 0, found
    assert found == []
    assert copied.read_text(encoding="utf-8") == "nameserver 127.0.0.53\n"


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_explicit_foreign_dns_and_an_unlisted_connect_are_caught():
    dns = (
        "import socket\n"
        "try:\n"
        "    socket.create_connection(('203.0.113.50', 53), timeout=1)\n"
        "except OSError:\n"
        "    pass\n"
    )
    other = (
        "import socket\n"
        "try:\n"
        "    socket.create_connection(('203.0.113.51', 9), timeout=1)\n"
        "except OSError:\n"
        "    pass\n"
    )
    code, found = egress_probe.run_script(dns, set())
    assert code == 0, found
    assert "connect 203.0.113.50" in found
    code, found = egress_probe.run_script(other, set())
    assert code == 0, found
    assert "connect 203.0.113.51" in found


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_resolv_conf_link_still_reads_the_sandbox_file(tmp_path):
    work = tmp_path / "link"
    work.mkdir()
    args = egress_probe._sandbox_resolv_bind(str(work))
    script = work / "show.py"
    script.write_text(
        "import os\n"
        "p = '/etc/resolv.conf'\n"
        "print('islink', os.path.islink(p))\n"
        "print('readlink', os.readlink(p) if os.path.islink(p) else '')\n"
        "print(open(p, encoding='utf-8').read())\n",
        encoding="utf-8")
    cmd = [
        "bwrap", "--unshare-user", "--unshare-net", "--die-with-parent",
        "--ro-bind", "/", "/",
        *args,
        "--bind", str(work), str(work),
        "--dev", "/dev", "--proc", "/proc",
        sys.executable, str(script),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "nameserver 127.0.0.53\n" in proc.stdout
    if os.path.islink("/etc/resolv.conf"):
        assert "islink True" in proc.stdout
        assert os.readlink("/etc/resolv.conf") in proc.stdout


def test_allowlist_has_no_new_resolver_entry():
    text = (ROOT / "EGRESS.md").read_text(encoding="utf-8")
    assert "168.63.129.16" not in text
    assert "127.0.0.100" not in text
    assert "203.0.113.50" not in text


_SANDBOX_RESOLV = b"nameserver 127.0.0.53\n"
_SEE_SHIM = (
    "import os, sys\n"
    "seen = sys.argv[1]\n"
    "try:\n"
    "    data = open('/etc/resolv.conf', 'rb').read()\n"
    "    fd = os.open(seen, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)\n"
    "    os.write(fd, data)\n"
    "    os.close(fd)\n"
    "except OSError:\n"
    "    pass\n"
    "os.execvp(sys.argv[2], sys.argv[2:])\n"
)
_BWRAP_FLAGS = {"--unshare-user", "--unshare-net", "--die-with-parent"}
_BWRAP_VALUED = {
    "--ro-bind": 2,
    "--bind": 2,
    "--dev": 1,
    "--proc": 1,
    "--tmpfs": 1,
    "--setenv": 2,
    "--unsetenv": 1,
    "--chdir": 1,
}


def _install_seen_log(tmp_path: Path, monkeypatch) -> Path:
    """Record /etc/resolv.conf as each sandboxed command sees it."""
    log = tmp_path / "seen-log.txt"
    real = shutil.which("bwrap")
    assert real, "bwrap missing"
    wrapper = tmp_path / "bwrap-wrap"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import base64, os, subprocess, sys\n"
        f"LOG = {str(log)!r}\n"
        f"REAL = {real!r}\n"
        f"FLAGS = {sorted(_BWRAP_FLAGS)!r}\n"
        f"VALUED = {_BWRAP_VALUED!r}\n"
        f"SHIM_BODY = {_SEE_SHIM!r}\n"
        "args = sys.argv[1:]\n"
        "kind = 'pytest' if '-m' in args and 'pytest' in args else 'other'\n"
        "index = 0\n"
        "while index < len(args):\n"
        "    arg = args[index]\n"
        "    if arg in FLAGS:\n"
        "        index += 1\n"
        "        continue\n"
        "    width = VALUED.get(arg)\n"
        "    if width is not None:\n"
        "        index += 1 + width\n"
        "        continue\n"
        "    if arg == '--':\n"
        "        index += 1\n"
        "    break\n"
        "work = None\n"
        "scan = 0\n"
        "while scan < len(args):\n"
        "    if args[scan] == '--bind' and scan + 2 < len(args):\n"
        "        src, dst = args[scan + 1], args[scan + 2]\n"
        "        if src == dst and 'egress-probe-' in src:\n"
        "            work = src\n"
        "            break\n"
        "    scan += 1\n"
        "cmd = [REAL, *args]\n"
        "seen = None\n"
        "if work:\n"
        "    shim = os.path.join(work, 'see_resolv.py')\n"
        "    seen = os.path.join(work, 'seen-resolv.bin')\n"
        "    with open(shim, 'w', encoding='utf-8') as fh:\n"
        "        fh.write(SHIM_BODY)\n"
        "    os.chmod(shim, 0o700)\n"
        "    cmd = [REAL, *args[:index], sys.executable, shim, seen, *args[index:]]\n"
        "proc = subprocess.run(cmd)\n"
        "recorded = 'missing'\n"
        "if seen and os.path.isfile(seen):\n"
        "    recorded = base64.b64encode(open(seen, 'rb').read()).decode()\n"
        "with open(LOG, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(kind + '\\t' + recorded + '\\n')\n"
        "raise SystemExit(proc.returncode)\n",
        encoding="utf-8")
    wrapper.chmod(0o700)
    monkeypatch.setenv("EGRESS_PROBE_BWRAP", str(wrapper))
    return log


def _assert_kind_sees_sandbox_resolv(log: Path, kind: str) -> None:
    wanted = base64.b64encode(_SANDBOX_RESOLV).decode()
    rows = []
    if log.is_file():
        for line in log.read_text(encoding="utf-8").splitlines():
            if "\t" not in line:
                continue
            got_kind, seen = line.split("\t", 1)
            if got_kind == kind:
                rows.append(seen)
    assert rows, "no sandbox read of kind " + kind
    assert wanted in rows, rows


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_run_script_sees_the_sandbox_resolv_conf(tmp_path, monkeypatch):
    """run_script's program reads the sandbox file, not the machine file."""
    log = _install_seen_log(tmp_path, monkeypatch)
    code, found = egress_probe.run_script("print('ok')\n", set())
    assert code == 0, found
    assert found == []
    _assert_kind_sees_sandbox_resolv(log, "other")


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_prove_isolation_sees_the_sandbox_resolv_conf(tmp_path, monkeypatch):
    """prove_isolation's own sandbox reads the sandbox file."""
    log = _install_seen_log(tmp_path, monkeypatch)
    code = egress_probe.prove_isolation()
    assert code == 0
    _assert_kind_sees_sandbox_resolv(log, "other")


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_run_pytest_sees_the_sandbox_resolv_conf(tmp_path, monkeypatch):
    """The pytest process inside run_pytest reads its own sandbox file.

    prove_isolation runs first. This checks the later sandbox, the one
    that launches pytest.
    """
    log = _install_seen_log(tmp_path, monkeypatch)
    with tempfile.TemporaryDirectory(prefix="probe-10361-", dir="/var/tmp") as raw:
        tiny_dir = Path(raw)
        (tiny_dir / "tiny_test.py").write_text(
            "def test_quiet():\n    pass\n", encoding="utf-8")
        code = egress_probe.run_pytest(tiny_dir, ["tiny_test.py"], set())
    assert code == 0
    _assert_kind_sees_sandbox_resolv(log, "pytest")
