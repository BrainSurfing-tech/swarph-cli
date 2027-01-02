"""Fixture-only custody, dispatch and recovery checks; no gateway or credentials."""
import json
import os
import stat
from types import SimpleNamespace

import pytest

from swarph_cli.commands import mesh, peer_rotate as pr
from swarph_cli import main as entry

OP = "fixture-operator-credential"
MARKER = "fixture-sensitive-arg-7359"
NEW = "fixture-rotated-credential"
ARGS = ["rotate", "test-peer", "--expected-gen", "2", "--out", "/output/private/new",
        "--token-file", "/input/private/key", "--gateway", "https://fixture.invalid"]


@pytest.mark.parametrize("argv", [
    ["mesh", "--json", "whoami", "--token", MARKER],
    ["mesh", "-q", "whoami", MARKER],
    ["mesh", "rotate", "test-peer", "--unknown-token", MARKER],
    ["mesh", "whoami", "--token-file", "unused", MARKER],
    ["mesh", "--as", MARKER, "whoami"],
    ["mesh", "send", "whoami", "--kind", "answer", "--content", "ok", "--bad", MARKER],
    ["--json", "mesh", "whoami", "--token", MARKER],
    ["--temperature", MARKER, "rotate"],
    [MARKER, "mesh", "whoami"],
])
def test_dispatch_refuses_without_echo(argv, capsys, caplog, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected dispatch")
    for module, name in [(entry, "_run_one_shot"), (mesh, "_run_send"),
                         (pr, "_credential"), (pr, "_request")]:
        monkeypatch.setattr(module, name, unexpected)
    assert entry.main(argv) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "invalid arguments: --token-file FILE required; argv credentials refused\n"
    assert MARKER not in caplog.text


@pytest.mark.parametrize("payload", ["whoami", "rotate", "please rotate it"])
def test_valid_payload_not_intercepted(payload, monkeypatch):
    sent = []
    def fake_send(args):
        sent.append(args.content)
        return 0
    async def fake_prompt(args):
        sent.append(args.prompt)
        return 0
    monkeypatch.setattr(mesh, "_run_send", fake_send)
    monkeypatch.setattr(entry, "_run_one_shot", fake_prompt)
    assert entry.main(["mesh", "send", "peer", "--kind", "answer", "--content", payload]) == 0
    assert entry.main(["--", payload]) == 0
    assert sent == [payload, payload]


@pytest.fixture
def box(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("fixture uses POSIX descriptors")
    root = tmp_path / "fs"
    root.mkdir(mode=0o700)
    for arm in ("input", "output"):
        (root / arm).mkdir(mode=0o755)
        (root / arm / "private").mkdir(mode=0o700)
    key = root / "input/private/key"
    key.write_text(OP + "\n")
    key.chmod(0o600)
    real_open = os.open
    def fixture_open(path, flags, *args, **kw):
        if path == "/" and "dir_fd" not in kw:
            path = root
        return real_open(path, flags, *args, **kw)
    monkeypatch.setattr(os, "open", fixture_open)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)
    calls = []
    def request(url, method, path, body=None, token=None):
        calls.append((method, path))
        if method == "POST":
            assert token == OP and body == {"expected_key_generation": 2, "witness_dm_id": None}
            reserved = root / "output/private/new"
            assert reserved.stat().st_mode & 0o777 == 0o600 and reserved.read_bytes() == b""
            return 200, {"token": NEW, "name": "test-peer", "key_generation": 5}, 0
        assert token == NEW and path == "/whoami"
        return 200, {"peer":"test-peer", "regime":"per_peer_token", "key_generation":5}, 0
    monkeypatch.setattr(pr, "_request", request)
    return root, key, calls


def test_delivery(box, monkeypatch, capsys, caplog):
    root, key, calls = box
    synced = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(stat.S_IFMT(os.fstat(fd).st_mode)))
    assert mesh.run_mesh(ARGS) == 0
    assert synced == [stat.S_IFREG, stat.S_IFDIR]
    assert calls == [("POST", "/peers/test-peer/rotate"), ("GET", "/whoami")]
    assert (root / "output/private/new").read_text() == NEW + "\n"
    assert pr.run(["whoami", "--gateway","https://fixture.invalid","--token-file","/output/private/new"]) == 0
    output = capsys.readouterr()
    assert output.out.splitlines() == ["/output/private/new generation 5","test-peer generation 5"]
    assert not output.err and not any(s in caplog.text for s in (OP, NEW))
    assert not any(s in ARGS or s in os.environ.values() for s in (OP, NEW))


@pytest.mark.parametrize("arm", ["input", "output"])
@pytest.mark.parametrize("case", ["symlink","foreign","group-write","sticky","0750","missing"])
def test_walk(box, monkeypatch, arm, case):
    root, key, calls = box
    ancestor = root / arm
    parent = ancestor / "private"
    if case == "symlink":
        actual = ancestor.with_name("actual")
        ancestor.rename(actual)
        ancestor.symlink_to(actual, target_is_directory=True)
    elif case == "missing":
        parent.rename(ancestor / "unused")
    elif case == "foreign":
        foreign(monkeypatch, ancestor)
    elif case == "0750":
        parent.chmod(0o750)
    else:
        ancestor.chmod(0o775 if case == "group-write" else 0o1777)
    assert pr.run(ARGS) == 2 and not calls
    assert not (root / "output/private/new").exists()


def foreign(monkeypatch, path):
    ino = path.stat().st_ino
    original = os.fstat
    def check(fd):
        st = original(fd)
        if st.st_ino == ino:
            return SimpleNamespace(st_uid=os.geteuid()+10000, st_mode=st.st_mode, st_size=st.st_size)
        return st
    monkeypatch.setattr(os, "fstat", check)


@pytest.mark.parametrize("case", ["symlink","group","foreign","fifo","oversize","used"])
def test_files(box, monkeypatch, case):
    root, key, calls = box
    if case == "symlink":
        target = key.with_name("target")
        key.rename(target)
        key.symlink_to(target)
    elif case == "group":
        key.chmod(0o640)
    elif case == "foreign":
        foreign(monkeypatch, key)
    elif case == "fifo":
        key.unlink()
        os.mkfifo(key, 0o600)
    elif case == "oversize":
        key.write_bytes(b"x"*4097)
    else:
        (root/"output/private/new").write_bytes(b"keep")
    assert pr.run(ARGS) == 2 and not calls
    if case == "used":
        assert (root/"output/private/new").read_bytes() == b"keep"


def test_walk_survives_rename(box, monkeypatch):
    root, key, calls = box
    output = root / "output"
    saved = root / "original"
    checked_open = os.open
    def swapping(path, *args, **kw):
        fd = checked_open(path, *args, **kw)
        if path == "output":
            output.rename(saved)
            output.mkdir()
            (output / "private").mkdir(mode=0o700)
        return fd
    monkeypatch.setattr(os,"open",swapping)
    def refuse(*a, **k):
        assert (saved / "private/new").is_file()
        assert not (output / "private/new").exists()
        calls.append("refused")
        return 403, {}, 0
    monkeypatch.setattr(pr,"_request",refuse)
    assert pr.run(ARGS) == 2
    assert calls == ["refused"]
    assert saved.exists() and not list((saved/"private").iterdir()) and not list((output/"private").iterdir())


@pytest.mark.parametrize("mode", ["refused","lost","write","dirsync","verify"])
def test_recovery(box, monkeypatch, mode, capsys, caplog):
    root, key, calls = box
    original = pr._request
    def fail(*args, **kw):
        if mode == "refused":
            calls.append(("POST","rotate"))
            return 409, {"detail":OP}, 0
        if mode == "lost" or (mode == "verify" and args[1] == "GET"):
            calls.append((args[1],args[2]))
            raise OSError(OP)
        return original(*args, **kw)
    monkeypatch.setattr(pr,"_request",fail)
    def io(fd,*_):
        if mode=="write" or stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(NEW)
    if mode in ("write","dirsync"):
        monkeypatch.setattr(os,"write" if mode=="write" else "fsync",io)
    assert pr.run(ARGS) == 2
    assert sum(m=="POST" for m,p in calls) == 1
    err = capsys.readouterr().err
    assert all(s not in err + caplog.text for s in (OP,NEW))
    saved = root/"output/private/new"
    if mode == "refused":
        assert "409" in err and not saved.exists()
    elif mode == "verify":
        assert "saved, not verified" in err and "whoami --token-file" in err and saved.read_text().strip()==NEW
    else:
        assert "FRESH --out" in err and "generations" in err


def test_no_alternate_credential(box, monkeypatch, capsys):
    _, _, calls = box
    monkeypatch.setenv("MESH_GATEWAY_TOKEN", OP)
    assert pr.run(ARGS) == 2
    assert pr.run(ARGS[:6]) == 2
    monkeypatch.delenv("MESH_GATEWAY_TOKEN")
    assert pr.run([*ARGS, "--token", OP]) == 2
    assert not calls and OP not in capsys.readouterr().err


def test_native_windows_refused_before_file_access(monkeypatch, capsys):
    monkeypatch.setattr(pr, "os", SimpleNamespace(name="nt"))
    assert pr.run(ARGS) == 2 and "native Windows unsupported" in capsys.readouterr().err


def test_root_and_caller_owned_dirs_accepted(box, monkeypatch):
    root,key,_ = box
    ids = {p.stat().st_ino for p in (root, root/"input",root/"output",key)}
    original = os.fstat
    def mixed(fd):
        st = original(fd)
        return SimpleNamespace(st_uid=0 if st.st_ino in ids else 1234,
                               st_mode=st.st_mode, st_size=st.st_size)
    monkeypatch.setattr(os, "geteuid", lambda:1234)
    monkeypatch.setattr(os, "fstat", mixed)
    assert pr.run(ARGS) == 0


@pytest.mark.parametrize("changes", [{"peer":"other-peer"},{"key_generation":4},{"regime":"shared_token"}])
def test_verify_matches_issued_identity(box, monkeypatch, capsys, changes):
    root,_,calls = box
    original = pr._request
    def altered(*args, **kw):
        status,body,retry = original(*args, **kw)
        if args[1]=="GET":
            body.update(changes)
        return status,body,retry
    monkeypatch.setattr(pr,"_request",altered)
    assert pr.run(ARGS) == 2 and "saved, not verified" in capsys.readouterr().err
    assert (root/"output/private/new").read_text().strip()==NEW


def test_http_credentials_only_in_authorization(box, monkeypatch, capsys, caplog):
    from swarph_cli.commands import join
    import subprocess

    calls = []
    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "fixture.invalid"
        def connect(self):
            pass
        def request(self, method, path, data, headers):
            token = OP if method=="POST" else NEW
            assert headers.pop("Authorization") == "Bearer " + token
            assert all(s not in repr((path,data,headers,ARGS)) for s in (OP,NEW))
            calls.append(method)
        def getresponse(self):
            return self
        status = 200
        def read(self, limit):
            body = ({"token":NEW,"key_generation":5,"name":"test-peer"} if calls[-1]=="POST"
                    else {"peer":"test-peer","regime":"per_peer_token","key_generation":5})
            return json.dumps(body).encode()
        def getheader(self, name, default):
            return default
        def close(self):
            pass
    monkeypatch.setattr(subprocess,"Popen",lambda *a,**k: pytest.fail("unexpected child"))
    monkeypatch.setattr(join.http.client,"HTTPSConnection",Connection)
    monkeypatch.setattr(pr,"_request",join._request)
    assert pr.run(ARGS) == 0 and calls == ["POST","GET"]
    out,err = capsys.readouterr()
    assert all(s not in out + err + caplog.text for s in (OP,NEW))
