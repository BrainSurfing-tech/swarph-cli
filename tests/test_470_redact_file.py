"""Card #470. ``swarph redact FILE`` cleans a file and never shows what it cut.

Every secret here is made at run time; none stands in this file.
"""
from __future__ import annotations

import base64
import json
import os
import random
import secrets
import stat
import subprocess
import sys
import uuid
from types import SimpleNamespace

import pytest

from swarph_cli import main as main_mod


def _run(*argv) -> int:
    return main_mod.main(["redact", *map(str, argv)])


def _github() -> str:
    return "gh" + "p_" + secrets.token_hex(18)


def _pem() -> str:
    body = "\n".join(secrets.token_urlsafe(48) for _ in range(5))
    kind = "RSA PRIVATE " + "KEY-----"
    return f"-----BEGIN {kind}\n{body}\n-----END {kind}"


def _write(path, text: str):
    path.write_bytes(text.encode("utf-8"))
    return path


def _symlink(link, target, **kw):
    try:
        link.symlink_to(target, **kw)
    except OSError:
        pytest.skip("this account may not create symlinks")


def test_prints_cleaned_text_and_leaves_the_file(tmp_path, capfdbinary):
    key = _github()
    f = _write(tmp_path / "note.md", f"\ufeffé first\r\nkey {key} end\r\nlast, no newline")
    before = (f.read_bytes(), f.stat().st_mtime_ns)
    assert _run(f) == 0
    out, err = capfdbinary.readouterr()
    assert out == "\ufeffé first\r\nkey [REDACTED:GITHUB_TOKEN] end\r\nlast, no newline".encode()
    assert key.encode() not in out + err
    assert (f.read_bytes(), f.stat().st_mtime_ns) == before


def test_a_real_pipe_gets_the_exact_bytes(tmp_path):
    f = _write(tmp_path / "note.md", "é\nb\r\nc")
    done = subprocess.run([sys.executable, "-m", "swarph_cli.main", "redact", str(f)],
                          capture_output=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, "é\nb\r\nc".encode(), b"")


@pytest.mark.parametrize("mode", [(), ("--check",), ("--in-place",)])
def test_opt_out_does_not_switch_it_off(tmp_path, capfd, monkeypatch, mode):
    from swarph_cli.redact import redact_opt_out_context

    log = tmp_path / "audit.log"
    monkeypatch.setenv("SWARPH_REDACT_OPTOUT", "1")
    monkeypatch.setenv("SWARPH_REDACT_AUDIT_LOG", str(log))
    key = _github()
    f = _write(tmp_path / "note.md", f"{key}\n")
    with redact_opt_out_context():
        assert _run(f, *mode) == (1 if mode == ("--check",) else 0)
    out, err = capfd.readouterr()
    assert key not in out + err
    assert "GITHUB_TOKEN" in out + f.read_text(encoding="utf-8")
    assert not log.exists()


def test_random_tokens_go_and_ids_stay(tmp_path, capfd):
    rng = random.Random(470)  # a fixed seed: with new tokens each time, luck can reach the limit (#2247)
    for _ in range(4):
        tokens = [base64.urlsafe_b64encode(rng.randbytes(32)).decode().rstrip("=") for _ in range(3000)]
        f = _write(tmp_path / "tokens.txt", "\n".join(tokens) + "\n")
        assert _run(f, "--in-place") == 0
        left = set(f.read_text(encoding="utf-8").split("\n")) & set(tokens)
        assert len(left) < 30, f"{len(left)} of 3000 stay"
    ids = [secrets.token_hex(20) for _ in range(1000)] + [str(uuid.uuid4()) for _ in range(1000)]
    f = _write(tmp_path / "ids.txt", "\n".join(ids) + "\n")
    before = (f.read_bytes(), f.stat().st_mtime_ns, f.stat().st_ino)
    assert _run(f, "--check") == 0
    assert _run(f, "--in-place") == 0
    assert (f.read_bytes(), f.stat().st_mtime_ns, f.stat().st_ino) == before
    assert capfd.readouterr().out == ""


def test_check_prints_only_class_and_line(tmp_path, capfd):
    one, two, three = _github(), _github(), _github()
    text = (f"[REDACTED:API_KEY] was cut before\n{one} and {two}\n\n"
            f"{_pem()}\nplain\n{three}\n")
    f = _write(tmp_path / "note.md", text)
    assert _run(f, "--check") == 1
    out, err = capfd.readouterr()
    # The key block is lines 4 to 10, so the last find is on line 12.
    assert out.replace("\r\n", "\n") == (
        "line 2: GITHUB_TOKEN\nline 2: GITHUB_TOKEN\n"
        "line 4: PEM_PRIVATE_KEY\nline 12: GITHUB_TOKEN\n")
    assert err == ""
    assert f.read_bytes() == text.encode()


def test_check_when_a_custom_rule_takes_line_breaks(tmp_path, capfd, monkeypatch):
    monkeypatch.setenv("SWARPH_REDACT_CUSTOM_RULES", json.dumps([["block", "(?s)<<.*?>>"]]))
    f = _write(tmp_path / "note.md", "a\n<<x\ny>>\nb\n")
    assert _run(f, "--check") == 1
    assert capfd.readouterr().out.split() == ["line", "?:", "CUSTOM:BLOCK"]


def test_broken_custom_rule_is_refused_without_its_text(tmp_path, capfd, monkeypatch):
    secret = _github()
    f = _write(tmp_path / "note.md", f"{secret}\n")
    for rules in (f"[{secret}", json.dumps([[secret]]), json.dumps([["x", f"({secret}"]])):
        monkeypatch.setenv("SWARPH_REDACT_CUSTOM_RULES", rules)
        for mode in ((), ("--check",), ("--in-place",)):
            assert _run(f, *mode) == 2
    out, err = capfd.readouterr()
    assert out == "" and secret not in err
    assert "SWARPH_REDACT_CUSTOM_RULES" in err
    assert f.read_bytes() == f"{secret}\n".encode()


def test_in_place_keeps_mode_and_a_second_run_changes_nothing(tmp_path, capfd):
    key = _github()
    f = _write(tmp_path / "note.md", f"a\r\n{key}\r\n{_pem()}\r\npassword = {key[:12]}\r\n")
    os.chmod(f, 0o640)
    mode = stat.S_IMODE(f.stat().st_mode)
    assert _run(f, "--in-place") == 0
    first = (f.read_bytes(), f.stat().st_mtime_ns, f.stat().st_ino)
    assert first[0] == (b"a\r\n[REDACTED:GITHUB_TOKEN]\r\n[REDACTED:PEM_PRIVATE_KEY]\r\n"
                        b"password = [REDACTED:DSN_CREDENTIAL]\r\n")
    assert stat.S_IMODE(f.stat().st_mode) == mode
    assert _run(f, "--in-place") == 0
    assert _run(f, "--check") == 0
    assert (f.read_bytes(), f.stat().st_mtime_ns, f.stat().st_ino) == first
    assert os.listdir(tmp_path) == ["note.md"]
    out, err = capfd.readouterr()
    assert out == "" and key not in err


@pytest.mark.skipif(not hasattr(os, "getgroups"), reason="needs POSIX groups")
def test_in_place_keeps_the_group_or_refuses(tmp_path, monkeypatch, capfd):
    f = _write(tmp_path / "note.md", f"{_github()}\n")
    others = [g for g in os.getgroups() if g != f.stat().st_gid]
    if not others:
        pytest.skip("this account is in one group only")
    os.chown(f, -1, others[0])
    before = f.read_bytes()

    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted")

    with monkeypatch.context() as m:
        m.setattr(os, "chown", refuse)
        assert _run(f, "--in-place") == 2
    assert "owner or group" in capfd.readouterr().err
    assert f.read_bytes() == before and os.listdir(tmp_path) == ["note.md"]
    assert _run(f, "--in-place") == 0
    assert f.stat().st_gid == others[0] and f.read_bytes() != before


def test_a_text_that_needs_two_passes_is_finished_in_one_run(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARPH_REDACT_CUSTOM_RULES", json.dumps([["pair", "ab"]]))
    f = _write(tmp_path / "note.md", "x\n")
    from swarph_cli.commands import redact_file

    real = redact_file.redact_text_forced
    monkeypatch.setattr(redact_file, "redact_text_forced",
                        lambda t, **k: real(t.replace("one", "ab", 1) if "ab" not in t else t, **k))
    _write(f, "one one\n")
    assert _run(f, "--in-place") == 0
    assert f.read_text(encoding="utf-8") == "[REDACTED:CUSTOM:PAIR] [REDACTED:CUSTOM:PAIR]\n"


def test_never_settling_text_is_refused(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("SWARPH_REDACT_CUSTOM_RULES", json.dumps([["r", "RED"]]))
    f = _write(tmp_path / "note.md", "RED\n")
    assert _run(f, "--in-place") == 2
    assert "still changing" in capfd.readouterr().err
    assert f.read_bytes() == b"RED\n"


@pytest.mark.parametrize("mode", [(), ("--check",), ("--in-place",)])
def test_refused_files_stay_as_they_are(tmp_path, capfd, mode):
    key = _github()
    target = _write(tmp_path / "target.md", f"{key}\n")
    bad = tmp_path / "latin1.txt"
    bad.write_bytes(b"caf\xe9 " + key.encode())
    folder = tmp_path / "folder"
    folder.mkdir()
    for path, words in ((folder, "is a folder"), (tmp_path / "gone", "no such file"),
                        (bad, "is not UTF-8")):
        assert _run(path, *mode) == 2
        out, err = capfd.readouterr()
        assert out == "" and words in err and key not in err
    assert bad.read_bytes() == b"caf\xe9 " + key.encode()
    assert target.read_bytes() == f"{key}\n".encode()
    assert sorted(os.listdir(tmp_path)) == ["folder", "latin1.txt", "target.md"]


@pytest.mark.parametrize("mode", [(), ("--check",), ("--in-place",)])
def test_symlink_is_refused(tmp_path, capfd, mode):
    key = _github()
    target = _write(tmp_path / "target.md", f"{key}\n")
    link = tmp_path / "link.md"
    _symlink(link, target)
    assert _run(link, *mode) == 2
    out, err = capfd.readouterr()
    assert out == "" and ": is a symlink" in err and key not in err
    assert link.is_symlink() and target.read_bytes() == f"{key}\n".encode()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_pipe_is_refused_without_waiting(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    done = subprocess.run([sys.executable, "-m", "swarph_cli.main", "redact", str(tmp_path / "pipe")],
                          capture_output=True, timeout=60)
    assert done.returncode == 2 and b"regular file" in done.stderr


def test_in_place_refuses_a_second_hard_link(tmp_path, capfd):
    key = _github()
    f = _write(tmp_path / "note.md", f"{key}\n")
    try:
        os.link(f, tmp_path / "other.md")
    except OSError:
        pytest.skip("no hard links here")
    assert _run(f, "--in-place") == 2
    assert "hard link" in capfd.readouterr().err
    assert f.read_bytes() == f"{key}\n".encode()


@pytest.mark.parametrize("step", ["fsync", "replace"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError(28, "No space left on device")])
def test_interrupted_in_place_leaves_the_old_file(tmp_path, monkeypatch, capfd, step, error):
    key = _github()
    f = _write(tmp_path / "note.md", f"{key}\n")
    before = (f.read_bytes(), f.stat().st_mtime_ns)

    def fail(*a, **k):
        raise error

    monkeypatch.setattr(os, step, fail)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            _run(f, "--in-place")
    else:
        assert _run(f, "--in-place") == 2
        assert "No space left" in capfd.readouterr().err
    assert (f.read_bytes(), f.stat().st_mtime_ns) == before
    assert os.listdir(tmp_path) == ["note.md"]


def test_killed_in_place_leaves_the_old_file_and_no_secret_beside_it(tmp_path):
    key = _github()
    f = _write(tmp_path / "note.md", f"{key}\n")
    code = ("import os, sys\n"
            "from swarph_cli.main import main\n"
            "os.replace = lambda *a: os._exit(9)\n"
            "main(['redact', sys.argv[1], '--in-place'])\n")
    done = subprocess.run([sys.executable, "-c", code, str(f)], capture_output=True, timeout=60)
    assert done.returncode == 9
    assert f.read_bytes() == f"{key}\n".encode()
    left = [p for p in tmp_path.iterdir() if p != f]
    assert len(left) == 1 and key.encode() not in left[0].read_bytes() + done.stdout + done.stderr


def _mode(f, monkeypatch):
    f.chmod(0o444)


def _link(f, monkeypatch):
    try:
        os.link(f, f.parent.parent / "other.md")
    except OSError:
        pytest.skip("no hard links here")


def _told(name):
    """The file system says another owner or group; a real change needs root."""
    def change(f, monkeypatch):
        real = os.lstat

        def lstat(path, *a, **k):
            st = real(path, *a, **k)
            values = {n: getattr(st, n) for n in dir(st) if n.startswith("st_")}
            return SimpleNamespace(**{**values, name: getattr(st, name) + 1})

        monkeypatch.setattr(os, "lstat", lstat)
    return change


@pytest.mark.parametrize("change", [_mode, _link, _told("st_uid"), _told("st_gid")],
                         ids=["mode", "links", "owner", "group"])
def test_the_last_look_sees_more_than_the_content(tmp_path, monkeypatch, capfd, change):
    folder = tmp_path / "in"
    folder.mkdir()
    f = _write(folder / "note.md", f"{_github()}\n")
    before, real = f.read_bytes(), os.fsync

    def change_then_sync(fd):
        change(f, monkeypatch)
        real(fd)

    monkeypatch.setattr(os, "fsync", change_then_sync)
    assert _run(f, "--in-place") == 2
    assert "was changed" in capfd.readouterr().err
    assert f.read_bytes() == before
    assert os.listdir(folder) == ["note.md"]


@pytest.mark.parametrize("name", ["run.cmd", "run.exe", "run.sh"])
def test_in_place_works_on_a_name_that_windows_can_run(tmp_path, name):
    key = _github()
    f = _write(tmp_path / name, f"{key}\n")
    assert _run(f, "--in-place") == 0
    assert key.encode() not in f.read_bytes()


def test_the_help_promises_no_lock(capsys):
    with pytest.raises(SystemExit):
        _run("--help")
    text = " ".join(capsys.readouterr().out.split())
    for words in ("nobody else writes", "a last look and no lock", "ACLs and extended attributes",
                  "as root in a folder that others can write"):
        assert words in text


def test_a_file_that_changes_meanwhile_is_not_overwritten(tmp_path, monkeypatch, capfd):
    f = _write(tmp_path / "note.md", f"{_github()}\n")
    real = os.fsync

    def append_then_sync(fd):
        with open(f, "ab") as fh:
            fh.write(b"new line\n")
        real(fd)

    monkeypatch.setattr(os, "fsync", append_then_sync)
    assert _run(f, "--in-place") == 2
    assert "was changed" in capfd.readouterr().err
    assert f.read_bytes().endswith(b"\nnew line\n")
    assert os.listdir(tmp_path) == ["note.md"]
