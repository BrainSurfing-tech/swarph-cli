"""Card #136: a subprocess call under src has a timeout, or a reason in this list."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import swarph_cli.proc_limit as proc_limit

# Captured before the suite's autouse guard replaces subprocess.run.
_REAL_RUN = subprocess.run

SRC = Path(__file__).resolve().parents[1] / "src"
FUNCS = {"run", "call", "check_call", "check_output"}

# Meant to last. No timeout. The comment sits on the call.
LASTING = (
    ("swarph_cli/commands/spawn.py", '[tmux, "attach"',
     "lasting: tmux attach stays until the operator detaches"),
    ("swarph_cli/commands/add.py", '"-m", "pip"',
     "lasting: pip runs until the install finishes; cutting it leaves a half-installed environment"),
    ("swarph_cli/commands/memory_sync.py", '"git", "clone"',
     "lasting: a first clone has no bound; a later pull is bounded"),
    ("swarph_cli/commands/spawn.py", "[binary, *argv[1:]], env=env)",
     "lasting: the cell runs in the foreground until it exits"),
)

# Popen() has no timeout parameter. A waited one stands here with its bound.
POPEN_REASONS = (
    ("swarph_cli/usage/codex.py", "deadline",
     "app-server reads stop at a deadline, then the process group is killed"),
    ("swarph_cli/commands/codex_waker.py", "events.get",
     "the reply wait is events.get with a timeout, then the child is killed"),
    ("swarph_cli/commands/identity_provision.py", "threading.Timer",
     "a timer kills the child, then wait uses a timeout"),
)


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8-sig")


def _enclosing_function(tree: ast.AST, node: ast.AST):
    found = None
    for parent in ast.walk(tree):
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(parent):
                if child is node:
                    found = parent
                    break
            if found is not None and node in ast.walk(found):
                # Keep the innermost function that contains the node.
                inner = found
                for sub in ast.walk(found):
                    if sub is not found and isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if any(child is node for child in ast.walk(sub)):
                            inner = sub
                return inner
    return found


def _bound_name(fn: ast.AST, popen: ast.Call):
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Assign) and sub.value is popen and len(sub.targets) == 1:
            target = sub.targets[0]
            if isinstance(target, ast.Name):
                return ("name", target.id)
            if isinstance(target, ast.Attribute):
                return ("attr", target.attr)
    return None


def _waits_on(fn: ast.AST, bound) -> list[ast.Call]:
    kind, ident = bound
    found = []
    for sub in ast.walk(fn):
        if not isinstance(sub, ast.Call) or not isinstance(sub.func, ast.Attribute):
            continue
        if sub.func.attr not in {"wait", "communicate"}:
            continue
        value = sub.func.value
        if kind == "name" and isinstance(value, ast.Name) and value.id == ident:
            found.append(sub)
        elif kind == "attr" and isinstance(value, ast.Attribute) and value.attr == ident:
            found.append(sub)
    return found


def untimed_calls(text: str, rel: str) -> list[str]:
    """run/call/check_call/check_output with no timeout and no lasting reason."""
    tree = ast.parse(text)
    problems = []
    lines = text.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
            and func.attr in FUNCS
        ):
            continue
        if any(kw.arg == "timeout" for kw in node.keywords):
            continue
        source = ast.get_source_segment(text, node) or ""
        window = "\n".join(lines[max(0, node.lineno - 4): node.lineno])
        if any(rel == path and needle in source and comment in window
               for path, needle, comment in LASTING):
            continue
        problems.append(f"{rel}:{node.lineno} {func.attr} has no timeout")
    return problems


def waited_popen_without_a_timeout(text: str, rel: str) -> list[str]:
    tree = ast.parse(text)
    problems = []
    listed = any(rel == path and token in text for path, token, _reason in POPEN_REASONS)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
            and func.attr == "Popen"
        ):
            continue
        fn = _enclosing_function(tree, node)
        if fn is None:
            continue
        bound = _bound_name(fn, node)
        if bound is None:
            continue
        waits = _waits_on(fn, bound)
        if not waits:
            continue
        if all(any(kw.arg == "timeout" for kw in wait.keywords) for wait in waits):
            continue
        if listed:
            continue
        problems.append(f"{rel}:{node.lineno} waited Popen has no timeout")
    return problems


def test_src_calls_have_a_timeout_or_a_reason():
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        rel = str(path.relative_to(SRC))
        text = _text(path)
        problems.extend(untimed_calls(text, rel))
        problems.extend(waited_popen_without_a_timeout(text, rel))
    assert problems == []


def test_the_reason_list_is_in_this_file_and_in_the_tree():
    """One short list. Each entry is a real call, not a comment with nothing under it."""
    here = Path(__file__).read_text(encoding="utf-8")
    assert "LASTING" in here and "POPEN_REASONS" in here
    for path, needle, comment in LASTING:
        text = _text(SRC / path)
        assert needle in text
        assert comment in text
    for path, token, reason in POPEN_REASONS:
        text = _text(SRC / path)
        assert token in text
        assert reason  # the list carries the reason next to the call


def test_synthetic_untimed_call_is_red():
    text = textwrap.dedent(
        """\
        import subprocess
        def plant():
            subprocess.run(["echo", "plant-10829"])
        """
    )
    problems = untimed_calls(text, "swarph_cli/commands/planted.py")
    assert problems
    assert "has no timeout" in problems[0]


def test_limits_leave_room_for_a_slow_good_run():
    assert proc_limit.LOOP_S >= 30
    assert proc_limit.COMMAND_S >= 60
    assert proc_limit.GIT_LOCAL_S >= 60
    assert proc_limit.GIT_NETWORK_S >= 180


def test_a_patched_runner_still_sees_the_call():
    seen = {}

    def runner(argv, **kwargs):
        seen["argv"] = argv
        seen["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(argv, 0)

    proc_limit.call(runner, ["git", "commit"], timeout=5, group=True, role="command")
    assert seen["argv"] == ["git", "commit"]
    assert seen["timeout"] == 5


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    else:
        return True


def _hang_script(tmp_path: Path, pidfile: Path) -> list[str]:
    script = tmp_path / "hang.py"
    script.write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        f"Path({str(pidfile)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


def test_loop_child_that_never_answers(tmp_path, capsys):
    proc_limit._streak.clear()
    proc_limit._loud.clear()
    pidfile = tmp_path / "pid"
    argv = _hang_script(tmp_path, pidfile)
    for _ in range(4):
        with pytest.raises(subprocess.TimeoutExpired):
            proc_limit.call(
                subprocess.run, argv, timeout=2, role="loop", site="card136.loop",
            )
    err = capsys.readouterr().err
    assert err.count("this tick given up") == 4
    assert err.count("three times in a row") == 1
    assert pidfile.exists()
    assert not _alive(int(pidfile.read_text(encoding="utf-8").strip()))


def test_command_child_that_never_answers(tmp_path, capsys):
    pidfile = tmp_path / "pid"
    argv = _hang_script(tmp_path, pidfile)

    def run_command() -> int:
        try:
            proc_limit.call(
                subprocess.run, argv, timeout=2, role="command", site="card136.command",
            )
        except subprocess.TimeoutExpired:
            return 1
        return 0

    assert run_command() == 1
    err = capsys.readouterr().err
    joined = " ".join(argv)
    assert f"{joined} timed out after 2s and did not finish." in err
    assert pidfile.exists()
    assert not _alive(int(pidfile.read_text(encoding="utf-8").strip()))


def _git(repo: Path, *args: str, check: bool = True):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check, capture_output=True, text=True,
    )


def test_hung_commit_hook_clears_the_lock_and_the_child(tmp_path, capsys, monkeypatch):
    # A terminal must not skip the process group. Password prompts use
    # /dev/tty; the group is what clears the hook.
    monkeypatch.setattr(sys, "stdin", type("TTY", (), {"isatty": staticmethod(lambda: True)})())
    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    hook_dir = repo / ".git" / "hooks"
    _git(repo, "config", "core.hooksPath", str(hook_dir))
    pidfile = tmp_path / "hookpid"
    hook = hook_dir / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        f"echo $$ > {sh_quote(pidfile)}\n"
        "sleep 60\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    (repo / "f").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "f")
    with pytest.raises(subprocess.TimeoutExpired):
        proc_limit.call(
            _REAL_RUN,
            ["git", "-C", str(repo), "commit", "-m", "x"],
            timeout=3, role="command", group=True, grace=0.4, check=True,
        )
    assert not (repo / ".git" / "index.lock").exists()
    assert pidfile.exists()
    assert not _alive(int(pidfile.read_text(encoding="utf-8").strip()))
    err = capsys.readouterr().err
    assert "timed out after 3s and did not finish." in err
    (repo / "g").write_text("y\n", encoding="utf-8")
    added = _git(repo, "add", "g")
    assert added.returncode == 0


def test_slow_good_commit_still_lands(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    hook_dir = repo / ".git" / "hooks"
    _git(repo, "config", "core.hooksPath", str(hook_dir))
    hook = hook_dir / "pre-commit"
    hook.write_text("#!/bin/sh\nsleep 0.4\n", encoding="utf-8")
    hook.chmod(0o755)
    (repo / "f").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "f")
    completed = proc_limit.call(
        _REAL_RUN,
        ["git", "-C", str(repo), "commit", "-m", "slow but good"],
        timeout=20, role="command", group=True, grace=0.4, check=True,
    )
    assert completed.returncode == 0
    log = _git(repo, "log", "-1", "--oneline")
    assert "slow but good" in log.stdout


def sh_quote(path: Path) -> str:
    return "'" + str(path).replace("'", "'\\''") + "'"
