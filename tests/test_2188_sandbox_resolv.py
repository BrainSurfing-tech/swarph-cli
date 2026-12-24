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


def _install_bwrap_log(tmp_path: Path, monkeypatch) -> Path:
    """Record each bwrap argv's resolv bind, then exec the real bwrap."""
    log = tmp_path / "bwrap-log.txt"
    real = shutil.which("bwrap")
    assert real, "bwrap missing"
    wrapper = tmp_path / "bwrap-wrap"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import base64, os, sys\n"
        f"LOG = {str(log)!r}\n"
        f"REAL = {real!r}\n"
        "args = sys.argv[1:]\n"
        "bind = 'missing'\n"
        "if '/etc/resolv.conf' in args:\n"
        "    i = args.index('/etc/resolv.conf')\n"
        "    prev = args[i - 1] if i else ''\n"
        "    if prev and os.path.isfile(prev):\n"
        "        bind = base64.b64encode(open(prev, 'rb').read()).decode()\n"
        "kind = 'pytest' if '-m' in args and 'pytest' in args else 'other'\n"
        "with open(LOG, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(kind + '\\t' + bind + '\\n')\n"
        "os.execv(REAL, [REAL, *args])\n",
        encoding="utf-8")
    wrapper.chmod(0o700)
    monkeypatch.setenv("EGRESS_PROBE_BWRAP", str(wrapper))
    return log


def _assert_kind_binds_sandbox_resolv(log: Path, kind: str) -> None:
    wanted = base64.b64encode(_SANDBOX_RESOLV).decode()
    rows = []
    if log.is_file():
        for line in log.read_text(encoding="utf-8").splitlines():
            if "\t" not in line:
                continue
            got_kind, bind = line.split("\t", 1)
            if got_kind == kind:
                rows.append(bind)
    assert rows, "no bwrap invocation of kind " + kind
    assert wanted in rows, rows


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_run_script_places_its_own_resolv_bind(tmp_path, monkeypatch):
    """run_script's own argv carries the bind.

    A machine file that already names 127.0.0.53 still leaves this red
    when that line is removed, because the recorded file is missing.
    """
    log = _install_bwrap_log(tmp_path, monkeypatch)
    code, found = egress_probe.run_script("print('ok')\n", set())
    assert code == 0, found
    assert found == []
    _assert_kind_binds_sandbox_resolv(log, "other")


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_prove_isolation_places_its_own_resolv_bind(tmp_path, monkeypatch):
    """prove_isolation's own argv carries the bind, separate from run_script."""
    log = _install_bwrap_log(tmp_path, monkeypatch)
    code = egress_probe.prove_isolation()
    assert code == 0
    _assert_kind_binds_sandbox_resolv(log, "other")


@pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")
def test_run_pytest_places_its_own_resolv_bind(tmp_path, monkeypatch):
    """The pytest invocation inside run_pytest carries its own bind.

    prove_isolation runs first and has a bind of its own; this checks the
    later argv, the one that launches pytest.
    """
    log = _install_bwrap_log(tmp_path, monkeypatch)
    with tempfile.TemporaryDirectory(prefix="probe-10358-", dir="/var/tmp") as raw:
        tiny_dir = Path(raw)
        (tiny_dir / "tiny_test.py").write_text(
            "def test_quiet():\n    pass\n", encoding="utf-8")
        code = egress_probe.run_pytest(tiny_dir, ["tiny_test.py"], set())
    assert code == 0
    _assert_kind_binds_sandbox_resolv(log, "pytest")
