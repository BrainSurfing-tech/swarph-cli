"""Card #2189. A pytest session must really start, and UDP without connect is seen.

On main, python with no pytest module still ends at status 0, and sendto,
sendmsg and sendmmsg to an unlisted address never appear in the trace.
"""
import io
import shlex
import sys
from contextlib import redirect_stderr
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import egress_probe  # noqa: E402

_LINUX = pytest.mark.skipif(sys.platform != "linux", reason="bwrap --unshare-net is Linux")

_SENDMMSG = r'''
import ctypes, ctypes.util, socket, sys
libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)

class InAddr(ctypes.Structure):
    _fields_ = [("s_addr", ctypes.c_uint32)]

class SockaddrIn(ctypes.Structure):
    _fields_ = [
        ("sin_family", ctypes.c_ushort),
        ("sin_port", ctypes.c_uint16),
        ("sin_addr", InAddr),
        ("sin_zero", ctypes.c_char * 8),
    ]

class In6Addr(ctypes.Structure):
    _fields_ = [("s6_addr", ctypes.c_ubyte * 16)]

class SockaddrIn6(ctypes.Structure):
    _fields_ = [
        ("sin6_family", ctypes.c_ushort),
        ("sin6_port", ctypes.c_uint16),
        ("sin6_flowinfo", ctypes.c_uint32),
        ("sin6_addr", In6Addr),
        ("sin6_scope_id", ctypes.c_uint32),
    ]

class Iovec(ctypes.Structure):
    _fields_ = [("iov_base", ctypes.c_void_p), ("iov_len", ctypes.c_size_t)]

class Msghdr(ctypes.Structure):
    _fields_ = [
        ("msg_name", ctypes.c_void_p),
        ("msg_namelen", ctypes.c_uint32),
        ("msg_iov", ctypes.POINTER(Iovec)),
        ("msg_iovlen", ctypes.c_size_t),
        ("msg_control", ctypes.c_void_p),
        ("msg_controllen", ctypes.c_size_t),
        ("msg_flags", ctypes.c_int),
    ]

class Mmsghdr(ctypes.Structure):
    _fields_ = [("msg_hdr", Msghdr), ("msg_len", ctypes.c_uint32)]

def sendmmsg(fam, ip, port):
    if fam == socket.AF_INET:
        sa = SockaddrIn()
        sa.sin_family = socket.AF_INET
        sa.sin_port = socket.htons(port)
        raw = socket.inet_aton(ip)
        sa.sin_addr.s_addr = int.from_bytes(raw, "little")
        namelen = ctypes.sizeof(sa)
    else:
        sa = SockaddrIn6()
        sa.sin6_family = socket.AF_INET6
        sa.sin6_port = socket.htons(port)
        raw = socket.inet_pton(socket.AF_INET6, ip)
        sa.sin6_addr.s6_addr = (ctypes.c_ubyte * 16).from_buffer_copy(raw)
        namelen = ctypes.sizeof(sa)
    buf = ctypes.create_string_buffer(b"c")
    iov = Iovec(ctypes.cast(buf, ctypes.c_void_p), 1)
    hdr = Mmsghdr()
    hdr.msg_hdr.msg_name = ctypes.cast(ctypes.pointer(sa), ctypes.c_void_p)
    hdr.msg_hdr.msg_namelen = namelen
    hdr.msg_hdr.msg_iov = ctypes.pointer(iov)
    hdr.msg_hdr.msg_iovlen = 1
    libc.sendmmsg.argtypes = [ctypes.c_int, ctypes.POINTER(Mmsghdr), ctypes.c_uint, ctypes.c_int]
    libc.sendmmsg.restype = ctypes.c_int
    sock = socket.socket(fam, socket.SOCK_DGRAM)
    rc = libc.sendmmsg(sock.fileno(), ctypes.byref(hdr), 1, 0)
    if rc < 0:
        print("sendmmsg errno", ctypes.get_errno(), file=sys.stderr)
    sock.close()

sendmmsg(%s, %s, 9)
'''


def _pytest(tree: Path, paths: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stderr(buf):
        code = egress_probe.run_pytest(tree, paths, set())
    return code, buf.getvalue()


def _tree(tmp_path: Path, body: str, name: str = "test_sample.py") -> Path:
    tree = tmp_path / "tree"
    tests = tree / "tests"
    tests.mkdir(parents=True)
    (tests / name).write_text(body, encoding="utf-8")
    return tree


def _udp(call: str, family: str, ip: str) -> str:
    if call == "sendmmsg":
        fam = "socket.AF_INET" if family == "v4" else "socket.AF_INET6"
        return _SENDMMSG % (fam, repr(ip))
    if family == "v4":
        addr = repr((ip, 9))
        maker = "socket.AF_INET"
    else:
        addr = repr((ip, 9, 0, 0))
        maker = "socket.AF_INET6"
    if call == "sendto":
        invoke = f"sock.sendto(b'a', {addr})"
    elif call == "sendmsg":
        invoke = f"sock.sendmsg([b'b'], [], 0, {addr})"
    else:
        raise AssertionError(call)
    return (
        "import socket\n"
        f"sock = socket.socket({maker}, socket.SOCK_DGRAM)\n"
        "try:\n"
        f"    {invoke}\n"
        "except OSError:\n"
        "    pass\n"
        "sock.close()\n"
    )


def _assert_reported(source: str, ip: str) -> None:
    code, found = egress_probe.run_script(source, set())
    assert code == 0, found
    assert f"connect {ip}" in found, found


@_LINUX
def test_python_without_pytest_ends_status_2(tmp_path, monkeypatch):
    real = shlex.quote(sys.executable)
    # run_pytest mounts a tmpfs on /tmp, then binds the tree back. The stand-in
    # has to live in that tree or the sandbox cannot exec it.
    tree = _tree(tmp_path, "def test_ok():\n    assert True\n")
    wrapper = tree / "no-pytest"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-m" ] && [ "$2" = "pytest" ]; then\n'
        '  echo "No module named pytest" >&2\n'
        "  exit 1\n"
        "fi\n"
        f"exec {real} \"$@\"\n",
        encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setattr(egress_probe.sys, "executable", str(wrapper))
    code, err = _pytest(tree, ["tests/test_sample.py"])
    assert code == 2, err
    assert "isolation-unproven:" in err
    assert "pytest session did not start" in err
    assert "No module named pytest" in err


@_LINUX
def test_pytest_dies_before_session_ends_status_2(tmp_path):
    tree = _tree(tmp_path, "def test_ok():\n    assert True\n")
    (tree / "tests" / "conftest.py").write_text(
        "import os\n"
        "import sys\n"
        "def pytest_configure(config):\n"
        "    sys.stderr.write('died before session start\\n')\n"
        "    sys.stderr.flush()\n"
        "    os._exit(1)\n",
        encoding="utf-8")
    code, err = _pytest(tree, ["tests/test_sample.py"])
    assert code == 2, err
    assert "isolation-unproven:" in err
    assert "pytest session did not start" in err
    assert "died before session start" in err


@_LINUX
def test_exit_1_after_a_real_session_is_judged_on_the_trace(tmp_path):
    tree = _tree(tmp_path, "def test_x():\n    assert False\n")
    code, err = _pytest(tree, ["tests/test_sample.py"])
    assert code == 0, err
    assert "isolation-unproven:" not in err


@_LINUX
def test_quiet_session_is_success(tmp_path):
    tree = _tree(tmp_path, "def test_ok():\n    assert True\n")
    code, err = _pytest(tree, ["tests/test_sample.py"])
    assert code == 0, err
    assert "isolation-unproven:" not in err


@_LINUX
@pytest.mark.parametrize(
    ("call", "family", "ip"),
    [
        ("sendto", "v4", "203.0.113.50"),
        ("sendto", "v6", "2001:db8::50"),
        ("sendmsg", "v4", "203.0.113.51"),
        ("sendmsg", "v6", "2001:db8::51"),
        ("sendmmsg", "v4", "203.0.113.52"),
        ("sendmmsg", "v6", "2001:db8::52"),
    ],
)
def test_unconnected_udp_to_an_unlisted_address_is_reported(call, family, ip):
    _assert_reported(_udp(call, family, ip), ip)


def test_violations_name_unconnected_udp_of_both_families():
    """The address parser, without a sandbox. A missing family is red here."""
    trace = "\n".join([
        '1 1.0 sendto(3, "a", 1, 0, {sa_family=AF_INET, sin_port=htons(9), '
        'sin_addr=inet_addr("203.0.113.50")}, 16) = 1',
        '1 1.1 sendto(3, "a", 1, 0, {sa_family=AF_INET6, sin6_port=htons(9), '
        'inet_pton(AF_INET6, "2001:db8::50", &sin6_addr)}, 28) = 1',
        '1 1.2 sendmsg(3, {msg_name={sa_family=AF_INET, sin_port=htons(9), '
        'sin_addr=inet_addr("203.0.113.51")}}, 0) = 1',
        '1 1.3 sendmsg(3, {msg_name={sa_family=AF_INET6, '
        'inet_pton(AF_INET6, "2001:db8::51", &sin6_addr)}}, 0) = 1',
        '1 1.4 sendmmsg(3, [{msg_hdr={msg_name={sa_family=AF_INET, '
        'sin_addr=inet_addr("203.0.113.52")}}}], 1, 0) = 1',
        '1 1.5 sendmmsg(3, [{msg_hdr={msg_name={sa_family=AF_INET6, '
        'inet_pton(AF_INET6, "2001:db8::52", &sin6_addr)}}}], 1, 0) = 1',
        '1 1.6 sendto(3, "e", 1, 0, {sa_family=AF_INET, '
        'sin_addr=inet_addr("127.0.0.1")}, 16) = 1',
        '1 1.7 sendto(3, "e", 1, 0, {sa_family=AF_INET6, '
        'inet_pton(AF_INET6, "::1", &sin6_addr)}, 28) = 1',
    ])
    found = egress_probe.violations(trace, set())
    for ip in (
        "203.0.113.50", "2001:db8::50",
        "203.0.113.51", "2001:db8::51",
        "203.0.113.52", "2001:db8::52",
    ):
        assert f"connect {ip}" in found, found
    assert "127.0.0.1" not in " ".join(found)
    assert "::1" not in " ".join(found)
    assert found.count("connect 203.0.113.50") == 1


def test_connected_send_line_does_not_add_a_second_finding():
    trace = "\n".join([
        '1 1.0 connect(4, {sa_family=AF_INET, sin_port=htons(9), '
        'sin_addr=inet_addr("203.0.113.70")}, 16) = 0',
        '1 1.1 sendto(4, "d", 1, 0, NULL, 0) = 1',
        '1 1.2 sendto(4, "e", 1, 0, {sa_family=AF_INET, sin_port=htons(9), '
        'sin_addr=inet_addr("203.0.113.70")}, 16) = 1',
    ])
    found = egress_probe.violations(trace, set())
    assert found == ["connect 203.0.113.70"]


@_LINUX
def test_udp_loopback_stays_ignored_and_an_unlisted_send_is_reported():
    source = (
        "import socket\n"
        "for fam, addr in (\n"
        "    (socket.AF_INET, ('127.0.0.1', 9)),\n"
        "    (socket.AF_INET6, ('::1', 9, 0, 0)),\n"
        "    (socket.AF_INET, ('203.0.113.50', 9)),\n"
        "):\n"
        "    sock = socket.socket(fam, socket.SOCK_DGRAM)\n"
        "    try:\n"
        "        sock.sendto(b'e', addr)\n"
        "    except OSError:\n"
        "        pass\n"
        "    sock.close()\n"
    )
    code, found = egress_probe.run_script(source, set())
    assert code == 0, found
    assert "connect 203.0.113.50" in found, found
    text = " ".join(found)
    assert "127.0.0.1" not in text
    assert "::1" not in text


@_LINUX
def test_connected_socket_send_adds_nothing_twice():
    source = (
        "import socket\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
        "try:\n"
        "    sock.connect(('203.0.113.70', 9))\n"
        "except OSError:\n"
        "    pass\n"
        "try:\n"
        "    sock.send(b'd')\n"
        "except OSError:\n"
        "    pass\n"
        "try:\n"
        "    sock.sendto(b'e', ('203.0.113.70', 9))\n"
        "except OSError:\n"
        "    pass\n"
        "sock.close()\n"
    )
    code, found = egress_probe.run_script(source, set())
    assert code == 0, found
    assert [item for item in found if "203.0.113.70" in item] == [
        "connect 203.0.113.70"
    ], found


# Hosted run 51665285575, py3.12, egress-probe-trace. ss asks the local
# kernel over netlink; the zeros are idiag fields, not the destination.
_NETLINK_V4 = (
    'sendmsg(3, {msg_name={sa_family=AF_NETLINK, nl_pid=0, nl_groups=00000000}, '
    'msg_namelen=12, msg_iov=[{iov_base=[{nlmsg_len=72, nlmsg_type=SOCK_DIAG_BY_FAMILY, '
    'nlmsg_flags=NLM_F_REQUEST|NLM_F_DUMP, nlmsg_seq=123456, nlmsg_pid=0}, '
    '{sdiag_family=AF_INET, sdiag_protocol=IPPROTO_TCP, idiag_ext=0, '
    'idiag_states=1<<TCP_CLOSE|1<<TCP_LISTEN, id={idiag_sport=htons(0), '
    'idiag_dport=htons(0), idiag_src=inet_addr("0.0.0.0"), '
    'idiag_dst=inet_addr("0.0.0.0"), idiag_if=0, idiag_cookie=[0, 0]}}], '
    'iov_len=72}], msg_iovlen=1, msg_controllen=0, msg_flags=0}, 0) = 72'
)
_NETLINK_V6 = (
    'sendmsg(3, {msg_name={sa_family=AF_NETLINK, nl_pid=0, nl_groups=00000000}, '
    'msg_namelen=12, msg_iov=[{iov_base=[{nlmsg_len=72, nlmsg_type=SOCK_DIAG_BY_FAMILY, '
    'nlmsg_flags=NLM_F_REQUEST|NLM_F_DUMP, nlmsg_seq=123456, nlmsg_pid=0}, '
    '{sdiag_family=AF_INET6, sdiag_protocol=IPPROTO_TCP, idiag_ext=0, '
    'idiag_states=1<<TCP_CLOSE|1<<TCP_LISTEN, id={idiag_sport=htons(0), '
    'idiag_dport=htons(0), inet_pton(AF_INET6, "::", &idiag_src), '
    'inet_pton(AF_INET6, "::", &idiag_dst), idiag_if=0, idiag_cookie=[0, 0]}}], '
    'iov_len=72}], msg_iovlen=1, msg_controllen=0, msg_flags=0}, 0) = 72'
)
# Captured from strace -s 2000 on this host: destination 203.0.113.50,
# IP_PKTINFO names 198.51.100.8 and 198.51.100.9.
_PKTINFO = (
    'sendmsg(3, {msg_name={sa_family=AF_INET, sin_port=htons(9), '
    'sin_addr=inet_addr("203.0.113.50")}, msg_namelen=16, '
    'msg_iov=[{iov_base="payload-203.0.113.77", iov_len=20}], msg_iovlen=1, '
    'msg_control=[{cmsg_len=28, cmsg_level=SOL_IP, cmsg_type=IP_PKTINFO, '
    'cmsg_data={ipi_ifindex=if_nametoindex("lo"), '
    'ipi_spec_dst=inet_addr("198.51.100.8"), ipi_addr=inet_addr("198.51.100.9")}}],'
    ' msg_controllen=32, msg_flags=0}, 0) = -1 ENETUNREACH (Network is unreachable)'
)


def test_netlink_diag_question_is_not_a_destination():
    """The artifact's IPv4 and IPv6 netlink questions name no destination."""
    found = egress_probe.violations(_NETLINK_V4 + "\n" + _NETLINK_V6, set())
    assert found == []


def test_send_reports_only_the_destination_address():
    """Control data is not the destination. A send to 0.0.0.0 or :: still is."""
    found = egress_probe.violations(_PKTINFO, set())
    assert found == ["connect 203.0.113.50"], found
    zeros = "\n".join([
        'sendto(3, "z", 1, 0, {sa_family=AF_INET, sin_port=htons(9), '
        'sin_addr=inet_addr("0.0.0.0")}, 16) = 1',
        'sendto(3, "z", 1, 0, {sa_family=AF_INET6, sin6_port=htons(9), '
        'sin6_flowinfo=htonl(0), inet_pton(AF_INET6, "::", &sin6_addr), '
        'sin6_scope_id=0}, 28) = 1',
    ])
    found = egress_probe.violations(zeros, set())
    assert found == ["connect 0.0.0.0", "connect ::"], found
