"""Card #2007: `swarph cell identity provision`, fixture-only.

A fake root tree (the uidmove_lib --test-root pattern), a fake HOME (conftest), fake
`codex`, `opencode` and `tmux` on PATH, a fake MCP server and a fake operator gateway.
Every child process must come from the fixture; nothing reaches the live box, sudo or a
real token.
"""
import builtins
import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarph_cli import __version__
from swarph_cli import main as entry
from swarph_cli.commands import identity_provision as ip

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX descriptors and passwd")

CELL = "probe-cell"
PIN = "a" * 40
URL = "http://100.64.0.9:8788"
SAMPLE = "fixture-sample-token-6d1f"  # token-shaped; must never surface anywhere
OLD_UUID = "01a2415d-0000-4000-8000-000000000001"
NEW_UUID = "02b2415d-0000-4000-8000-000000000002"
T0 = 1_800_000_000
FORBIDDEN = {"sudo", "runuser", "systemctl", "useradd"}

SERVER = f"""#!{sys.executable}
import json, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("swarph {__version__}")
    sys.exit(0)
if sys.argv[1:2] != ["mcp-server"]:
    sys.exit(0)
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        result = {{"protocolVersion": "2025-06-18", "capabilities": {{}}, "serverInfo": {{"name": "fake", "version": "1"}}}}
    elif msg["method"] == "tools/list":
        result = {{"tools": [{{"name": n}} for n in ("swarph_dm_send", "swarph_dm_thread", "swarph_dm_reply")]}}
    else:
        name, args = msg["params"]["name"], msg["params"]["arguments"]
        n2 = (Path(__file__).parent / "n2").read_text().strip()
        body = ({{"messages": [{{"id": args["message_id"], "content": "identity-canary-in " + n2 + " (no action)"}}]}}
                if name == "swarph_dm_thread" else {{"id": 201}})
        result = {{"content": [{{"type": "text", "text": json.dumps(body)}}], "isError": False}}
    print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": result}}), flush=True)
"""
CODEX = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
try:
    import tomllib
except ModuleNotFoundError:  # py3.10: pyproject's tomli fallback
    import tomli as tomllib
assert sys.argv[1:] == ["mcp", "get", "swarph", "--json"], sys.argv
doc = tomllib.loads((Path(os.environ["HOME"]) / ".codex/config.toml").read_text())
s = doc["mcp_servers"]["swarph"]
print(json.dumps({{"name": "swarph", "enabled": True,
                  "transport": {{"type": "stdio", "command": s["command"], "args": s["args"], "env": s["env"]}}}}))
"""
OPENCODE = f"""#!{sys.executable}
import os, sys
from pathlib import Path
here = Path(__file__).parent
if sys.argv[1:] == ["debug", "config"]:
    print((Path(os.environ["HOME"]) / ".config/opencode/opencode.json").read_text())
elif sys.argv[1:] == ["mcp", "list"]:
    print((here / "oc-list").read_text() if (here / "oc-list").exists() else "\\x1b[32m✓\\x1b[0m swarph connected")
"""
TMUX = f"""#!{sys.executable}
import sys
from pathlib import Path
if "has-session" in sys.argv:
    sys.exit(0 if (Path(__file__).parent / "tmux-session").exists() else 1)
print("codex resume x -a never")
"""


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _script(path, text, mode=0o755):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


@pytest.fixture(autouse=True)
def children(tmp_path, monkeypatch):
    """Every child process must be a fixture binary: tmux, pgrep, /opt and codex are real here."""
    real, seen = subprocess.Popen, []

    class Guard(real):
        def __init__(self, args, *a, **kw):
            argv = [args] if isinstance(args, str) else [str(x) for x in args]
            path = (kw.get("env") or os.environ).get("PATH")
            exe = argv[0] if "/" in argv[0] else shutil.which(argv[0], path=path)
            seen.append(argv)
            if not exe or not str(Path(exe).resolve()).startswith(str(tmp_path.resolve())):
                pytest.fail(f"child process outside the fixture: {argv[0]}")
            super().__init__(args, *a, **kw)
    monkeypatch.setattr(subprocess, "Popen", Guard)
    return seen


class Gateway:
    """The operator's gateway, as its `swarph` CLI would answer."""

    def __init__(self):
        self.calls, self.inbox, self.sent, self.rows = [], [], [], []

    def __call__(self, m, args):
        self.calls.append(list(args))
        if args[:3] == ["board", "obligations", "list"]:
            return json.dumps({"obligations": self.rows, "truncated": False, "as_of": "2026-12-14T00:00:00Z"})
        if args[:2] == ["mesh", "send"]:
            n = len(self.sent) + 1
            thread = f"{n:08x}-0000-4000-8000-{n:012x}"
            self.sent.append({"id": 100 + n, "thread": thread, "content": args[args.index("--content") + 1]})
            return f"sent id={100 + n} from=lab-ovh to={args[2]} kind=fyi thread={thread}\n"
        if args[:2] == ["mesh", "inbox"]:
            return json.dumps({"messages": self.inbox})
        raise AssertionError(args)


class World:
    def __init__(self, tmp, monkeypatch, capsys, provider="codex", moved=True):
        self.tmp, self.mp, self.capsys, self.provider = tmp, monkeypatch, capsys, provider
        self.user = CELL if provider == "codex" else f"cell-{CELL}"
        self.root = tmp / "root"
        self.bin = tmp / "bin"
        self.t = T0
        self.gw = Gateway()
        uid, gid = os.getuid(), os.getgid()
        r = self.root
        passwd = [f"ubuntu:x:{uid}:{gid}::/home/ubuntu:/bin/bash"]
        if provider == "opencode":
            passwd.append(f"cell-{CELL}:x:{uid}:{gid}::/home/cell-{CELL}:/bin/bash")
        elif moved:
            passwd.append(f"{CELL}:x:{uid}:{gid}::/home/{CELL}:/bin/bash")
        (r / "etc").mkdir(parents=True)
        (r / "etc/passwd").write_text("\n".join(passwd) + "\n")
        swarph = r / "home/ubuntu/.config/swarph"
        swarph.mkdir(parents=True)
        for name, text in ((f"{CELL}.peer_token", SAMPLE), ("lab-ovh.peer_token", "fixture-lab"),
                           ("other-cell.peer_token", "fixture-other"), ("config.yaml", "a: 1\n")):
            (swarph / name).write_text(text + "\n")
            (swarph / name).chmod(0o600)
        if provider == "codex" and moved:
            (r / f"home/{CELL}/{CELL}").mkdir(parents=True)
            (r / f"home/{CELL}").chmod(0o750)
            self.dropin(f"--deliver codex:{OLD_UUID}")
        elif provider == "codex":
            (r / f"home/ubuntu/{CELL}").mkdir(parents=True)
            (r / f"home/ubuntu/swarph_state/{CELL}").mkdir(parents=True)
        else:
            (r / f"home/cell-{CELL}").mkdir(parents=True)
        _script(r / "opt/swarph/bin/swarph", SERVER)
        _script(r / "opt/swarph/bin/python3", "#!/bin/sh\nexit 0\n")
        for rel in ip.CODEX_FILES:
            _script(r / "opt/codex" / rel, "fixture\n", 0o644 if rel.endswith(".json") else 0o755)
        self.results = r / f"var/lib/swarph-provision/{CELL}"
        self.results.mkdir(parents=True)
        for d in [r, *[p for p in r.rglob("*") if p.is_dir()]]:
            if not str(d).startswith(str(r / "home")):
                d.chmod(0o755)
        (r / "home").chmod(0o755)
        (r / "home/ubuntu").chmod(0o711)
        _script(self.bin / "tmux", TMUX)
        _script(self.bin / "codex", CODEX)
        _script(self.bin / "opencode", OPENCODE)
        monkeypatch.setattr(ip, "ROOT", str(r))
        monkeypatch.setattr(ip, "TRUSTED_UID", uid)
        monkeypatch.setattr(ip, "_operator", self.gw)
        monkeypatch.setattr(ip, "_clock", lambda: self.t)
        monkeypatch.setenv("PATH", f"{self.bin}:/usr/bin:/bin")
        monkeypatch.setenv("MESH_GATEWAY_URL", URL)
        self.jdir = Path.home() / ".local/state/swarph/provision" / CELL

    def dropin(self, deliver):
        d = self.root / f"etc/systemd/system/swarph-monitor@{CELL}.service.d"
        d.mkdir(parents=True, exist_ok=True)
        f = d / ip.DROPIN
        f.write_text(f"[Service]\nUser={CELL}\nExecStart=\nExecStart=/opt/swarph/bin/swarph mesh sidecar {deliver}\n")
        f.chmod(0o644)

    def result(self, name, text, rc=0):
        f = self.results / f"{name}.result"
        f.unlink(missing_ok=True)
        f.write_text(f"rc={rc}\n{text}\n")
        f.chmod(0o644)
        return f

    def go(self, *extra):
        argv = ["provision", CELL, "--provider", self.provider, "--os-user", self.user, "--uid-move-pin", PIN,
                "--operator-peer", "lab-ovh", *extra]
        rc = ip.run(argv)
        out = self.capsys.readouterr()
        return rc, out.out, out.err

    def journal(self):
        return json.loads((self.jdir / "journal.json").read_text())

    def phase(self, pid):
        return next(p for p in self.journal()["phases"] if p["id"] == pid)

    def sha(self):
        return self.journal()["manifest_sha256"]

    def row(self, i, content, **kw):
        base = {"id": i, "from_node": CELL, "to_node": "lab-ovh", "credential_author": CELL,
                "trusted_author_column": "credential_author", "reply_to": None, "thread_id": None,
                "created_at": _iso(self.t + 120), "content": content}
        return {**base, **kw}

    def plant(self, pid):
        """What the commander's paste of each held phase's block would have produced."""
        if pid == "P2":
            self.result("P2", f"head: {PIN}\ninventory_sha256: {'b' * 64}")
        elif pid == "P4":
            self.result("P4", f"manifest: {self.sha()}\nconfig ok\nmcp listed\nnote present")
        elif pid == "P5":
            self.result("P5-verify", f"after: {CELL} generation 7\nold: refused")
        elif pid == "P6" and self.provider != "codex":
            self.result("P6", "running: yes")
        elif pid == "P6" and not (self.results / "P6-session.result").exists():
            self.result("P6-session", f"session: {NEW_UUID}")
        elif pid == "P6":
            self.result("P6", f"pin: {NEW_UUID}\nactive: active")
            self.dropin("--deliver codex:@pin")
        elif pid == "P7":
            self.result("P7", "PASS  identity  runs as the cell\nPASS: 0 check(s) failed")
        elif pid == "P8":
            obs = self.phase("P8")["observed"]
            if not (self.results / "P8-c1.result").exists():
                self.result("P8-c1", f"manifest: {self.sha()}\nreceived: {obs['n2']}\nsent: 201")
                self.gw.inbox.append(self.row(201, f"identity-canary-out {obs['n1']}", thread_id=obs["c1_in"]["thread"]))
            else:
                self.gw.inbox.append(self.row(202, f"done {obs['n3']}", thread_id=obs["c2"]["thread"]))
        else:
            raise AssertionError(f"nothing to plant for {pid}")

    def advance(self, upto=None):
        """Run, plant what the held phase needs, repeat; stop when `upto` holds or at completion."""
        outs = []
        for _ in range(40):
            rc, out, err = self.go()
            outs.append(out + err)
            j = self.journal()
            if j["complete"] or (j["held"] and j["held"]["phase"] == upto):
                return rc, "".join(outs)
            self.plant(j["held"]["phase"])
        raise AssertionError("the flow did not converge:\n" + "".join(outs[-3:]))


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    return lambda sub="", **kw: World(tmp_path / sub if sub else tmp_path, monkeypatch, capsys, **kw)


def _snapshot(*tops):
    snap = {}
    for top in tops:
        for p in [top, *sorted(top.rglob("*"))]:
            st = os.lstat(p)
            digest = hashlib.sha256(p.read_bytes()).hexdigest() if stat.S_ISREG(st.st_mode) else None
            snap[str(p)] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_uid, st.st_size,
                            st.st_mtime_ns, digest)
    return snap


# 1 ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("provider", ["codex", "opencode"])
def test_dry_run_writes_nothing(world, provider, tmp_path, capsys):
    w = world(provider=provider, moved=False)
    before = _snapshot(tmp_path, Path.home())
    rc = entry.main(["cell", "identity", "provision", CELL, "--provider", provider, "--os-user", w.user, "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert _snapshot(tmp_path, Path.home()) == before
    heads = [ln for ln in out.splitlines() if ln.startswith("== P")]
    assert [h.split()[1] for h in heads] == [p for p, _, _ in ip.PHASES]
    sections = out.split("\n== P")[1:]
    for (pid, name, kind), head, section in zip(ip.PHASES, heads, sections):
        assert head == f"== {pid} {name} [{kind}]"
        commands = [ln for ln in section.splitlines()[1:] if ln and not ln.startswith(("#", "-- "))]
        assert bool(commands) == (kind != "OPERATOR") or (provider, pid) in (("opencode", "P3"), ("opencode", "P5")), pid
    assert out.count("-- post-check: ") == 10 and out.count("-- hold: ") == 10
    assert "sudo install -o root -g root -m 0644 /dev/stdin" in out
    assert not w.gw.calls and not w.jdir.exists()


# 2-5 ----------------------------------------------------------------------------------------
def test_refuses_euid0(world, monkeypatch):
    w = world()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    rc, out, err = w.go()
    assert rc == 2 and "euid 0" in err and not w.jdir.exists() and not w.gw.calls
    assert ip.run(["config", CELL, "--provider", "codex", "--manifest-sha", "c" * 64]) == 2


def test_codex_os_user_must_equal_cell(world):
    w = world()
    w.user = "someone-else"
    rc, out, err = w.go()
    assert rc == 2 and "--os-user must equal the cell" in err and not w.jdir.exists()


@pytest.mark.parametrize("name", ["lab-ovh", "ubuntu", "root", "../x", "Upper"])
def test_reserved_and_invalid_names(world, name):
    w = world()
    rc = ip.run(["provision", name, "--provider", "codex", "--os-user", name, "--uid-move-pin", PIN,
                 "--operator-peer", "lab-ovh"])   # lab-ovh is refused as the operator peer itself
    err = w.capsys.readouterr().err
    assert rc == 2 and "non-reserved name" in err
    assert not (Path.home() / ".local/state/swarph/provision").exists()


def _stub(**keys):
    path = Path.home() / ".config/swarph/cells" / f"{CELL}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}: {json.dumps(v)}\n" for k, v in keys.items()))
    return path


def test_stub_os_user_mismatch(world):
    w = world()
    _stub(os_user="ubuntu")
    rc, out, err = w.go()
    assert rc == 2 and "different os_user" in err and not w.jdir.exists()


# 6-8 ----------------------------------------------------------------------------------------
def test_manifest_change_refuses_resume(world):
    w = world()
    _stub(model="model-a")
    assert w.go()[0] == 3
    before = (w.jdir / "journal.json").read_bytes()
    _stub(model="model-sensitive-b")
    rc, out, err = w.go()
    assert rc == 2 and "manifest changed since P0 (field model)" in err
    assert "model-sensitive-b" not in out + err
    assert (w.jdir / "journal.json").read_bytes() == before


def test_lock_exclusive_and_stale_lock_holds(world):
    w = world()
    w.jdir.mkdir(parents=True)
    lock = w.jdir / "journal.lock"
    lock.write_text("99999\n")
    rc, out, err = w.go()
    assert rc == 3 and f"HOLD lock: remove {lock} after confirming pid 99999 is gone" in out
    assert lock.read_text() == "99999\n" and not (w.jdir / "journal.json").exists()
    lock.unlink()
    assert w.go()[0] == 3 and not lock.exists()   # a clean exit leaves no lock


def test_strict_phase_order(world):
    w = world(moved=False)
    rc, out = w.advance("P3")
    assert rc == 3 and "P3 (ROOT): the uid move" in out
    w.plant("P4")   # an out-of-order result is never read while P3 holds
    rc, out, err = w.go()
    assert "HOLD uid-move" in out and "rollback.py" in out
    assert "P5 verify-only" not in out and "mesh rotate" not in out
    assert [w.phase(p)["state"] for p in ("P4", "P5")] == ["planned", "planned"]


# 9 ------------------------------------------------------------------------------------------
def test_already_moved_cell_satisfied_by_probe(world):
    w = world()
    rc, out = w.advance("P5")
    assert w.phase("P3")["state"] == "satisfied" and "P3 (ROOT)" not in out
    assert "P5 verify-only" in out and "mesh rotate" not in out
    (w.root / f"home/ubuntu/.config/swarph/{CELL}.peer_token").unlink()
    w.result("P5-verify", f"after: {CELL} generation 7\nold: refused")
    rc, out, err = w.go()
    assert rc == 3 and "(b2) COMMANDER-only generation read" in out and "mesh rotate" not in out
    assert "HOLD rotate: old path absent; commander generation read required" in out
    assert w.phase("P5")["state"] == "printed"


# 10 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("case", ["symlink", "group-write", "foreign-owner", "rc1"])
def test_result_file_trust(world, monkeypatch, case):
    w = world()
    w.advance("P2")
    good = f"head: {PIN}\ninventory_sha256: {'b' * 64}"
    if case == "symlink":
        target = w.result("P2-real", good)
        (w.results / "P2.result").symlink_to(target)
    elif case == "rc1":
        w.result("P2", good, rc=1)
    else:
        f = w.result("P2", good)
        if case == "group-write":
            f.chmod(0o664)
    with monkeypatch.context() as spoof:
        if case == "foreign-owner":
            ino, real = (w.results / "P2.result").stat().st_ino, os.fstat
            spoof.setattr(os, "fstat", lambda fd: SimpleNamespace(
                st_uid=os.getuid() + 1, st_mode=real(fd).st_mode, st_size=real(fd).st_size)
                if real(fd).st_ino == ino else real(fd))
        rc, out, err = w.go()
    assert rc == 3 and "HOLD runtime" in out and w.phase("P2")["state"] != "passed"
    (w.results / "P2.result").unlink()   # control: the same content, trusted, passes
    w.result("P2", good)
    w.go()
    assert w.phase("P2")["state"] == "passed"


# 11 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("provider", ["codex", "opencode"])
def test_never_executes_privileged(world, monkeypatch, children, provider):
    for name in ("system", "execv", "execve", "execvp", "execvpe", "execl", "execlp", "spawnv"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, lambda *a, **k: pytest.fail("exec outside subprocess"))
    for name in ("posix_spawn", "posix_spawnp"):   # subprocess itself may use these: record, then call through
        if hasattr(os, name):
            real = getattr(os, name)
            monkeypatch.setattr(os, name, lambda path, argv, *a, _r=real, **k: children.append(list(argv)) or _r(path, argv, *a, **k))
    w = world(provider=provider)
    rc, out = w.advance()
    assert rc == 0 and w.journal()["complete"]
    assert children, "the spy saw nothing: the probes did not run"
    for argv in children:
        assert Path(argv[0]).name not in FORBIDDEN, argv
        assert not any(argv[i:i + 2] in (["mesh", "rotate"], ["mesh", "mint"]) for i in range(len(argv))), argv
    assert all(c[:2] != ["mesh", "rotate"] for c in w.gw.calls)


# 12 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("case", ["new>N+old-refused->pass", "new<=N->hold", "old-answers->fail",
                                  "new-line-missing->hold", "staged-file-left->hold"])
def test_p5_result(world, monkeypatch, case):
    w = world()
    w.advance("P5")
    w.result("P5-verify", "after: refused\nold: live")   # (a) fails: a rotate is required
    rc, out, err = w.go()
    block = out.split("# P5 rotate", 1)[1].split("\n", 1)[1].split("\nHOLD")[0]
    lines = [ln for ln in block.splitlines() if not ln.startswith("#")]
    assert lines[0].startswith("N=$(") and all(ln.startswith("&& ") for ln in lines[1:])
    assert lines[-1] == '&& shred -u "$S/new"' and w.journal()["point_of_no_return"]
    after = {"new<=N->hold": 7}.get(case, 8)
    old = "live" if case == "old-answers->fail" else "refused"
    text = f"before: {CELL} generation 7\n" + ("" if case == "new-line-missing->hold" else
                                              f"after: {CELL} generation {after}\n") + f"old: {old}"
    w.result("P5", text)
    if case == "staged-file-left->hold":
        (w.jdir / "stage.Ab12Cd34").mkdir()
        (w.jdir / "stage.Ab12Cd34/new").write_text(SAMPLE)
    opened = []
    real_open, real_builtin = os.open, builtins.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: opened.append(str(p)) or real_open(p, *a, **k))
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: opened.append(str(p)) or real_builtin(p, *a, **k))
    rc, out, err = w.go()
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(builtins, "open", real_builtin)
    assert not [p for p in opened if p.endswith((".peer_token", "/new"))], opened
    state = w.phase("P5")["state"]
    if case.endswith("->pass"):
        assert state == "passed" and w.phase("P5")["observed"]["generation"] == 8
    else:
        assert state != "passed" and rc == 3
        assert ("FAIL rotate: old generation live" if case == "old-answers->fail" else "HOLD rotate:") in out
        assert ip.ROLL_FORWARD in out


# 13-15 ------------------------------------------------------------------------------------
@pytest.fixture
def cellside(world, monkeypatch):
    def make(provider="codex", sub=""):
        w = world(provider=provider, sub=sub)
        monkeypatch.setattr(ip, "OPT_SWARPH", str(w.root / "opt/swarph/bin/swarph"))
        if provider == "opencode":
            _script(Path.home() / ".local/bin/swarph", SERVER)
            monkeypatch.setenv("OC_BIN", str(w.bin / "opencode"))
        w.cfg = Path.home() / (".codex/config.toml" if provider == "codex" else ".config/opencode/opencode.json")
        w.config = lambda: (ip.run(["config", CELL, "--provider", provider, "--manifest-sha", "c" * 64]),
                            *w.capsys.readouterr())
        return w
    return make


def test_codex_config_create_verify_refuse(cellside):
    w = cellside()
    rc, out, err = w.config()
    assert rc == 0 and out.splitlines() == [f"manifest: {'c' * 64}", "config ok", "mcp listed", "note present"]
    assert stat.S_IMODE(w.cfg.stat().st_mode) == 0o600 and stat.S_IMODE(w.cfg.parent.stat().st_mode) == 0o700
    first = w.cfg.read_bytes()
    assert w.config()[0] == 0 and w.cfg.read_bytes() == first   # verify: unchanged
    w.cfg.write_text(first.decode().replace(URL, "http://leaked-value.invalid:1"))
    rc, out, err = w.config()
    assert rc == 2 and "keys differ: mcp_servers.swarph.env.MESH_GATEWAY_URL" in err
    assert "leaked-value" not in out + err and "config ok" not in out


@pytest.mark.parametrize("listing", ["✓ swarph connected", "✓ swarph disconnected", "✗ swarph not connected",
                                     "✓ swarph failed (was connected)"])
def test_opencode_merge_keeps_keys_and_restores(cellside, listing):
    w = cellside("opencode")
    w.cfg.parent.mkdir(parents=True)
    original = json.dumps({"theme": "keep", "mcp": {"other": {"type": "remote", "url": "x"}}}, indent=1)
    w.cfg.write_text(original)
    (w.bin / "oc-list").write_text(f"\x1b[1m{listing}\x1b[0m\n")
    rc, out, err = w.config()
    backups = list(w.cfg.parent.glob("opencode.json.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == original
    if listing == "✓ swarph connected":
        merged = json.loads(w.cfg.read_text())
        assert rc == 0 and merged["theme"] == "keep" and merged["mcp"]["other"] == {"type": "remote", "url": "x"}
        assert merged["mcp"]["swarph"]["environment"]["SWARPH_PROXY_SOCKET"] == f"/run/swarph-proxy/{CELL}.sock"
    else:
        assert rc == 2 and w.cfg.read_text() == original
        assert f"backup {backups[0]} restored; host not restarted" in err and "mcp listed" not in out


def test_note_idempotent_symlink_and_claude_md_refusal(cellside, tmp_path):
    w = cellside()
    assert w.config()[0] == 0 and w.config()[0] == 0
    note = Path.home() / CELL / "AGENTS.md"
    assert note.read_text().count(ip.NOTE_END) == 1
    note.unlink()
    elsewhere = tmp_path / "elsewhere.md"
    elsewhere.write_text("untouched\n")
    note.symlink_to(elsewhere)
    rc, out, err = w.config()
    assert rc == 2 and "is a symlink" in err and elsewhere.read_text() == "untouched\n"
    o = cellside("opencode", sub="oc")
    o.cfg.parent.mkdir(parents=True)
    o.cfg.write_text("{}")
    claude = Path.home() / ".claude/CLAUDE.md"
    claude.parent.mkdir(parents=True)
    claude.write_text("mine\n")
    rc, out, err = o.config()
    assert rc == 2 and "opencode reads only one" in err
    assert o.cfg.read_text() == "{}" and not list(o.cfg.parent.glob("*.bak-*"))
    assert not (o.cfg.parent / "AGENTS.md").exists()


# 16 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("case", ["ok", "claimed-author", "shared-author", "before-rotate", "wrong-reply-to",
                                  "c2-timeout-hold"])
def test_canary(world, monkeypatch, case):
    w = world()
    w.advance("P8")
    obs = w.phase("P8")["observed"]
    cin = obs["c1_in"]
    assert w.gw.sent[0]["content"] == f"identity-canary-in {obs['n2']} (no action)"
    if case == "ok":   # the CELL side, against the fake provider stanza
        with monkeypatch.context() as cellside:
            cellside.setattr(ip, "OPT_SWARPH", str(w.root / "opt/swarph/bin/swarph"))
            (w.root / "opt/swarph/bin/n2").write_text(obs["n2"])   # read by the fake server beside it
            cfg = Path.home() / ".codex/config.toml"
            cfg.parent.mkdir()
            cfg.write_text(ip._codex_template({"home": Path.home(), "cell": CELL, "url": URL}))
            assert ip.run(["canary", CELL, "--provider", "codex", "--nonce", obs["n1"], "--in-id", str(cin["id"]),
                           "--manifest-sha", w.sha()]) == 0
        w.result("P8-c1", w.capsys.readouterr().out.strip())
    else:
        w.result("P8-c1", f"manifest: {w.sha()}\nreceived: {obs['n2']}\nsent: 201")
    kw = {"thread_id": cin["thread"]}
    if case == "claimed-author":
        kw["credential_author"] = "other-cell"
    if case == "shared-author":
        kw["trusted_author_column"] = "from_node"
    if case == "before-rotate":
        kw["created_at"] = _iso(w.t - 3600)
    if case == "wrong-reply-to":
        kw["reply_to"] = 999
    w.gw.inbox.append(w.row(201, f"identity-canary-out {obs['n1']}", **kw))
    rc, out, err = w.go()
    fail = {"claimed-author": "C1 credential_author", "shared-author": "C1 claimed or shared author",
            "before-rotate": "C1 reply created before the rotate",
            "wrong-reply-to": "C1 reply_to is not the canary-in id"}.get(case)
    if fail:
        assert rc == 3 and f"FAIL canary: {fail}" in out and w.phase("P8")["state"] != "passed"
        return
    assert "HOLD canary: C2 wake sent" in out
    if case == "c2-timeout-hold":
        w.t += ip.WAKE_TIMEOUT_S + 1
        assert "C2 timeout; one retry sent" in w.go()[1] and len(w.gw.sent) == 3
        w.t += ip.WAKE_TIMEOUT_S + 1
        rc, out, err = w.go()
        assert rc == 3 and "C2 timeout after the retry" in out and w.phase("P8")["state"] != "passed"
        return
    w.plant("P8")
    w.go()
    assert w.phase("P8")["state"] == "passed"


# 17 -----------------------------------------------------------------------------------------
def test_retire_gated_and_neighbours_untouched(world):
    w = world()
    swarph = w.root / "home/ubuntu/.config/swarph"
    old = swarph / f"{CELL}.peer_token"
    neighbours = {p.name: p.read_bytes() for p in swarph.iterdir() if p != old}
    w.advance("P8")
    w.plant("P8")
    w.go()   # C1 passes, C2 is sent
    j = w.journal()
    # a tampered journal: P8 looks done under this manifest, but never PASSED
    next(p for p in j["phases"] if p["id"] == "P8").update(state="satisfied", manifest_sha256=j["manifest_sha256"])
    (w.jdir / "journal.json").write_text(json.dumps(j))
    rc, out, err = w.go()
    assert rc == 3 and "HOLD retire: P5, P7 and P8 have not all passed" in out and old.exists()
    next(p for p in j["phases"] if p["id"] == "P8")["state"] = "held"
    (w.jdir / "journal.json").write_text(json.dumps(j))
    (w.bin / "tmux-session").write_text("")
    w.plant("P8")
    rc, out, err = w.go()
    assert rc == 3 and f"HOLD retire: ubuntu session ={CELL} still running" in out and old.exists()
    (w.bin / "tmux-session").unlink()
    rc, out, err = w.go()
    assert rc == 0 and w.journal()["complete"] and not os.path.lexists(old)
    assert {p.name: p.read_bytes() for p in swarph.iterdir()} == neighbours
    assert w.go()[1].strip() == f"{CELL}: complete; nothing changed"


# 18 -----------------------------------------------------------------------------------------
def test_no_secret_anywhere(world, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    w = world()
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", SAMPLE)
    rc, out, err = w.go()
    assert rc == 2 and "MESH_GATEWAY_TOKEN refused" in err and not w.jdir.exists()
    assert ip.run(["canary", CELL, "--provider", "codex", "--nonce", "0" * 8, "--in-id", "1",
                   "--manifest-sha", "c" * 64]) == 2
    monkeypatch.delenv("MESH_GATEWAY_TOKEN")
    new = w.root / f"home/{CELL}/.config/swarph/{CELL}.peer_token"
    new.parent.mkdir(parents=True)
    new.write_text(SAMPLE + "-new\n")
    rc, everything = w.advance()
    assert rc == 0
    seen = everything + w.capsys.readouterr().out + caplog.text
    seen += "".join(p.read_text() for p in w.jdir.rglob("*") if p.is_file())
    assert SAMPLE not in seen


# 19 -----------------------------------------------------------------------------------------
def test_journal_private_and_atomic(world, monkeypatch):
    w = world()
    w.go()
    assert stat.S_IMODE(w.jdir.stat().st_mode) == 0o700
    assert stat.S_IMODE((w.jdir / "journal.json").stat().st_mode) == 0o600
    j = w.journal()
    assert set(j) == {"version", "cell", "provider", "os_user", "manifest", "manifest_sha256", "phases",
                      "point_of_no_return", "held", "complete"}
    assert [p["id"] for p in j["phases"]] == [p for p, _, _ in ip.PHASES]
    assert j["held"] == {"phase": "P2", "line": "HOLD runtime: run the ROOT block above, then rerun; nothing changed"}
    sha = w.phase("P2")["block_sha256"]
    rc, out, err = w.go()   # a printed phase is reprinted byte-identical
    assert w.phase("P2")["block_sha256"] == sha and hashlib.sha256(
        out.split("\n", 1)[1].rsplit("\nHOLD", 1)[0].encode()).hexdigest() == sha
    assert ip.run(["status", CELL]) == 3
    assert w.capsys.readouterr().out == (f"{CELL}: HELD at P2 (runtime): HOLD runtime: run the ROOT block above, "
                                         f"then rerun; nothing changed; next: ROOT block {sha[:8]}\n")
    before = (w.jdir / "journal.json").read_bytes()
    w.plant("P2")
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    rc, out, err = w.go()
    assert rc == 2 and (w.jdir / "journal.json").read_bytes() == before
    assert not [p.name for p in w.jdir.iterdir() if p.name.endswith(".tmp") or p.name == "journal.lock"]


# 20 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("case", ["old-present-refused->satisfied", "old-absent-no-b2->hold",
                                  "old-absent-b2-clean->satisfied", "old-absent-new-token-invalid->not-satisfied",
                                  "old-absent-older-live-generation->fail"])
def test_p5_satisfied_needs_cell_whoami_and_proof(world, case):
    w = world()
    w.advance("P5")
    if "old-absent" in case:
        (w.root / f"home/ubuntu/.config/swarph/{CELL}.peer_token").unlink()
    after = "refused" if "invalid" in case else f"{CELL} generation 7"
    w.result("P5-verify", f"after: {after}\nold: refused")
    if "b2-clean" in case:
        w.result("P5-b2", "live: 7\nepoch: 7")
    if "older-live" in case:
        w.result("P5-b2", "live: 5 7\nepoch: 7")
    rc, out, err = w.go()
    state = w.phase("P5")["state"]
    if case.endswith("->satisfied"):
        assert state == "satisfied" and "mesh rotate" not in out
    elif case.endswith("no-b2->hold"):
        assert state == "printed" and "HOLD rotate: old path absent; commander generation read required" in out
        assert "(b2) COMMANDER-only generation read" in out and "mesh rotate" not in out
    else:
        assert state == "printed" and "# P5 rotate" in out
        if case.endswith("->fail"):
            assert "FAIL rotate: older generation live" in out
