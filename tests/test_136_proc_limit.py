"""Card #136: a subprocess call under src has a timeout, or a reason in this list."""

from __future__ import annotations

import ast
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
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
    ("swarph_cli/commands/spawn.py", "[binary, *argv[1:]]",
     "lasting: a cursor print with no caller limit runs until the agent exits"),
    ("swarph_cli/commands/spawn.py", "_sudo_has_session_argv",
     "lasting: sudo may ask for a password, and a limit would cut the typing off"),
    ("swarph_cli/commands/spawn.py", "start, env=env",
     "lasting: sudo may ask for a password, and a limit would cut the typing off"),
)

# A waited Popen is excused only inside the named function, not the whole file.
POPEN_REASONS = (
    ("swarph_cli/usage/codex.py", "read_app_server_rate_limits",
     "app-server reads stop at a deadline, then the process group is killed"),
    ("swarph_cli/commands/codex_waker.py", "_event",
     "the reply wait is events.get with a timeout, then the child is killed"),
    ("swarph_cli/commands/identity_provision.py", "_mcp",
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


def _real_timeout(node: ast.Call) -> bool:
    """A timeout keyword counts only when its value is not None."""
    for kw in node.keywords:
        if kw.arg != "timeout":
            continue
        value = kw.value
        if isinstance(value, ast.Constant) and value.value is None:
            return False
        return True
    return False


def _imported_subprocess_names(tree: ast.AST) -> dict[str, str]:
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.module != "subprocess":
            continue
        for alias in node.names:
            if alias.name in FUNCS:
                found[alias.asname or alias.name] = alias.name
    return found


def _call_label(func: ast.AST) -> "str | None":
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id == "subprocess" and func.attr in FUNCS:
            return func.attr
        if func.value.id == "proc_limit" and func.attr == "call":
            return "proc_limit.call"
    return None


def untimed_calls(text: str, rel: str) -> list[str]:
    """run/call/check_call/check_output with no real timeout and no lasting reason."""
    tree = ast.parse(text)
    problems = []
    lines = text.splitlines()
    imported = _imported_subprocess_names(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        label = _call_label(func)
        if label is None and isinstance(func, ast.Name) and func.id in imported:
            label = imported[func.id]
        if label is None or _real_timeout(node):
            continue
        if label != "proc_limit.call":
            source = ast.get_source_segment(text, node) or ""
            window = "\n".join(lines[max(0, node.lineno - 4): node.lineno])
            if any(rel == path and needle in source and comment in window
                   for path, needle, comment in LASTING):
                continue
        fn = _enclosing_function(tree, node)
        name = fn.name if fn is not None else "<module>"
        problems.append(f"{rel}:{node.lineno} {name} {label} has no timeout")
    return problems


def waited_popen_without_a_timeout(text: str, rel: str) -> list[str]:
    tree = ast.parse(text)
    problems = []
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
        if all(_real_timeout(wait) for wait in waits):
            continue
        if any(rel == path and fn.name == fname
               for path, fname, _reason in POPEN_REASONS):
            continue
        problems.append(
            f"{rel}:{node.lineno} {fn.name} waited Popen has no timeout")
    return problems


def test_src_calls_have_a_timeout_or_a_reason():
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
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
    assert "plant" in problems[0]
    assert "has no timeout" in problems[0]


def test_timeout_none_and_a_bare_import_and_a_helper_without_a_limit_are_red():
    text = textwrap.dedent(
        """\
        import subprocess
        from subprocess import run
        import swarph_cli.proc_limit as proc_limit
        def none_limit():
            subprocess.run(["echo"], timeout=None)
        def imported():
            run(["echo"])
        def helper():
            proc_limit.call(subprocess.run, ["echo"])
        """
    )
    problems = untimed_calls(text, "swarph_cli/commands/planted.py")
    joined = "\n".join(problems)
    assert "none_limit" in joined and "has no timeout" in joined
    assert "imported" in joined
    assert "helper" in joined and "proc_limit.call" in joined


def test_a_new_function_in_an_excused_file_is_red():
    text = textwrap.dedent(
        """\
        import subprocess
        def read_app_server_rate_limits():
            proc = subprocess.Popen(["codex"])
            proc.wait()
        def planted_wait():
            proc = subprocess.Popen(["codex"])
            proc.wait()
        """
    )
    problems = waited_popen_without_a_timeout(text, "swarph_cli/usage/codex.py")
    joined = "\n".join(problems)
    assert "planted_wait" in joined
    assert "read_app_server_rate_limits" not in joined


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
    if sys.platform == "win32":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        return str(pid) in (proc.stdout or "")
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
    pidfile = tmp_path / "pid"
    argv = _hang_script(tmp_path, pidfile)
    with pytest.raises(subprocess.TimeoutExpired):
        proc_limit.call(
            _REAL_RUN, argv, timeout=1, role="loop", site="card136.loop", grace=0.3,
        )
    err = capsys.readouterr().err
    assert "this tick given up" not in err
    assert "three times in a row" not in err
    assert pidfile.exists()
    assert not _alive(int(pidfile.read_text(encoding="utf-8").strip()))


def test_command_child_that_never_answers(tmp_path, capsys):
    pidfile = tmp_path / "pid"
    argv = _hang_script(tmp_path, pidfile)
    with pytest.raises(subprocess.TimeoutExpired):
        proc_limit.call(
            _REAL_RUN, argv, timeout=1, role="command", site="card136.command", grace=0.3,
        )
    assert capsys.readouterr().err == ""
    assert pidfile.exists()
    assert not _alive(int(pidfile.read_text(encoding="utf-8").strip()))


@pytest.fixture(autouse=True)
def _plain_git_settings(tmp_path_factory, monkeypatch):
    """No git call here reads the machine's own settings, from the first one on.

    With core.autocrlf=true, usual on Windows, a file is committed with other
    line ends than it has on disk. A test that dropped the setting later saw a
    changed file, but only when git looked into it again, so by chance (card #2245).
    """
    empty = tmp_path_factory.mktemp("gitsettings") / "gitconfig"
    empty.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))


def _git(repo: Path, *args: str, check: bool = True):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check, capture_output=True, text=True,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="no ps there")
@pytest.mark.parametrize("listed, code, expected", [
    ("4242 4200\n4243 4242\n77 1\n", 0, [4242, 4243]),
    ("4242 4200\n42", 0, []), ("4242 4200\n", 1, []), ("usage: ps\n", 0, []), ("", 0, []), ("1 2 3\n", 0, []),
    ("-1 4200\n0 4200\n1 4200\n-4242 4200\nME 4200\n", 0, []),
    (OSError("no ps"), 0, []), (subprocess.TimeoutExpired(["ps"], 5), 0, []),
])
def test_only_real_descendants_come_from_ps(monkeypatch, listed, code, expected):
    """A pid of 0 or below is a whole group to os.kill, and half a list may name a wrong parent."""
    def ps(argv, *, check=False, **k):
        if isinstance(listed, Exception):
            raise listed
        done = subprocess.CompletedProcess(argv, code, listed.replace("ME", str(os.getpid())), "")
        if check:
            done.check_returncode()
        return done

    monkeypatch.setattr(proc_limit, "_proc_tree", lambda: False)
    monkeypatch.setattr(proc_limit.subprocess, "run", ps)
    assert proc_limit._descendants(4200) == expected


@pytest.mark.parametrize("without_proc", [False, True])
def test_hung_commit_a_clears_the_lock_and_the_child(tmp_path, monkeypatch, without_proc):
    if without_proc:  # as on a Mac, where the descendants come from ps
        monkeypatch.setattr(proc_limit, "_proc_tree", lambda: False)
    if sys.platform == "win32":
        pytest.skip(
            "Windows ends the process with a hard kill, so git cannot clear index.lock")
    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "f").write_text("x\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "f")
    _git(repo, "commit", "-m", "init")
    (repo / "f").write_text("y\n", encoding="utf-8", newline="\n")
    hook_dir = repo / ".git" / "hooks"
    _git(repo, "config", "core.hooksPath", str(hook_dir))
    pidfile = tmp_path / "hookpid"
    hook = hook_dir / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        f"echo $$ > {sh_quote(pidfile)}\n"
        "sleep 60\n",
        encoding="utf-8", newline="\n",
    )
    hook.chmod(0o755)
    with pytest.raises(subprocess.TimeoutExpired):
        proc_limit.call(
            _REAL_RUN,
            ["git", "-C", str(repo), "commit", "-a", "-m", "x"],
            timeout=3, role="command", grace=1, check=True,
        )
    deadline = time.monotonic() + 1.0
    lock = repo / ".git" / "index.lock"
    pid = int(pidfile.read_text(encoding="utf-8").strip())
    while time.monotonic() < deadline and (lock.exists() or _alive(pid)):
        time.sleep(0.05)
    assert not lock.exists()
    assert pidfile.exists()
    assert not _alive(pid)
    (repo / "g").write_text("z\n", encoding="utf-8", newline="\n")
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
    hook.write_text("#!/bin/sh\nsleep 0.4\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    (repo / "f").write_text("x\n", encoding="utf-8", newline="\n")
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


def test_cleanup_asks_then_kills_and_does_not_raise(monkeypatch):
    """Point 1: no process group. A limit asks, then kills. Cleanup never raises."""
    source = Path(proc_limit.__file__).read_text(encoding="utf-8")
    assert "process_group" not in source
    assert "getpgid" not in source
    assert "killpg" not in source
    assert len(source.splitlines()) < 196
    killed = []

    def record(pid, sig):
        killed.append((pid, sig))

    monkeypatch.setattr(proc_limit.os, "kill", record)
    monkeypatch.setattr(proc_limit, "_proc_tree", lambda: False)

    class Proc:
        pid = 42

        def communicate(self, timeout=None, input=None):
            return b"", b""

        def poll(self):
            return None

    proc_limit._reap(Proc(), 0.01)
    assert [pid for pid, _sig in killed] == [42, 42]
    assert killed[0][1] == proc_limit.signal.SIGTERM
    assert killed[1][1] == getattr(proc_limit.signal, "SIGKILL", proc_limit.signal.SIGTERM)

    def boom(*_args, **_kwargs):
        raise OSError("no")

    monkeypatch.setattr(proc_limit.os, "kill", boom)
    monkeypatch.setattr(proc_limit.os, "listdir", boom)
    monkeypatch.setattr(proc_limit, "_proc_tree", lambda: True)
    proc_limit._reap(Proc(), 0.01)


def test_main_prints_one_sentence_and_returns_124(capsys, monkeypatch):
    """Point 2: one sentence, exit 124, and on Windows the lock is named."""
    from swarph_cli.main import _limit_status

    monkeypatch.setattr(sys, "platform", "linux")
    rc = _limit_status(subprocess.TimeoutExpired(["git", "push"], 60))
    err = capsys.readouterr().err
    assert rc == 124
    assert err.count("timed out after 60s and did not finish.") == 1
    assert "index.lock" not in err
    monkeypatch.setattr(sys, "platform", "win32")
    rc = _limit_status(subprocess.TimeoutExpired(["git", "commit"], 60))
    err = capsys.readouterr().err
    assert rc == 124
    assert "index.lock" in err
    assert "hard kill" in err
    rounded = proc_limit.command_sentence(["git", "push"], 59.99997123994399)
    assert "60s" in rounded
    assert "59.999" not in rounded


def test_helper_prints_nothing_on_a_limit(capsys):
    def runner(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(subprocess.TimeoutExpired):
        proc_limit.call(runner, ["git", "status"], timeout=3)
    assert capsys.readouterr().err == ""


def test_a_missing_limit_is_rejected():
    with pytest.raises(TypeError):
        proc_limit.call(lambda argv, **kwargs: None, ["echo"], timeout=None)


def test_tmux_notify_limit_returns_false(monkeypatch):
    """Point 3: a notice that hits its limit is a missed delivery, not a raise."""
    import swarph_cli.commands.mesh as mesh

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 60))

    monkeypatch.setattr(mesh.subprocess, "run", boom)
    assert mesh._tmux_notify("sess", 2) is False
    assert mesh._tmux_enter("sess") is False


def test_a_limit_is_unknown_not_dead(monkeypatch):
    """Point 4: a probe that hits its limit is unknown, which is not dead."""
    import swarph_cli.capture.liveness as liveness

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(liveness.subprocess, "run", boom)
    assert liveness._tmux_has_session("holder") is None
    assert liveness._pane_pids("holder") is None
    assert liveness.probe_holder_liveness("holder") is None


def test_unknown_session_does_not_start_tmux_new(monkeypatch, capsys):
    import swarph_cli.commands.watchdog as watchdog

    started = []
    monkeypatch.setattr(watchdog, "_tmux_session_exists", lambda name: None)
    monkeypatch.setattr(
        watchdog.proc_limit, "call",
        lambda *args, **kwargs: started.append(args),
    )
    assert watchdog._spawn_via_swarph("role", "sess") is None
    assert started == []
    assert "this tick given up" in capsys.readouterr().err

    monkeypatch.setattr(watchdog, "_tmux_session_exists", lambda name: True)
    monkeypatch.setattr(watchdog, "_tmux_kill_session", lambda name: None)
    assert watchdog._spawn_via_swarph("role", "sess") is None
    assert started == []
    assert "tmux kill-session" in capsys.readouterr().err


def test_opencode_limit_is_not_a_fresh_session(monkeypatch):
    import swarph_cli.commands.spawn as spawn

    monkeypatch.setattr(spawn, "_opencode_binary", lambda: "/bin/opencode")

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 15)

    monkeypatch.setattr(spawn.subprocess, "run", boom)
    cell = type("Cell", (), {"cwd": Path("/tmp"), "name": "t"})()
    with pytest.raises(subprocess.TimeoutExpired):
        spawn._opencode_prior_session(cell)


def test_spawn_pin_limit_is_named_and_continues(monkeypatch, capsys):
    import swarph_cli.commands.spawn as spawn

    monkeypatch.setenv("TMUX", "/tmp/tmux-0")

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 60)

    monkeypatch.setattr(spawn.subprocess, "run", boom)
    assert spawn._current_tmux_session() is None
    assert "the live pin was not recorded" in capsys.readouterr().err


def test_highlight_push_limit_is_not_retried(tmp_path, monkeypatch, capsys):
    """Point 5: one hung push is not tried again."""
    import swarph_cli.commands.highlight as highlight

    repo = tmp_path / "timeline"
    repo.mkdir()
    calls = []

    def fake_git(repo_arg, *args, check=False):
        calls.append(args)
        if args and args[0] == "push":
            raise subprocess.TimeoutExpired(["git", *args], 180)
        stdout = ""
        if args[:1] == ("rev-parse",) and "--is-inside-work-tree" in args:
            stdout = "true\n"
        elif "--abbrev-ref" in args:
            stdout = "main\n"
        elif args[:1] == ("remote",):
            stdout = "https://example.invalid/timeline.git\n"
        return subprocess.CompletedProcess(["git", *args], 0, stdout, "")

    monkeypatch.setattr(highlight, "_git", fake_git)
    with pytest.raises(subprocess.TimeoutExpired):
        highlight.run_highlight(
            ["--local", "--cell", "t", "--timeline-dir", str(repo), "a note"])
    assert [c for c in calls if c and c[0] == "push"] == [("push", "origin", "main")]
    err = capsys.readouterr().err
    assert "may or may not have reached the remote" in err
    assert "NOT pushed" not in err
    assert "after retries" not in err


def test_memory_sync_names_unpushed_commits(tmp_path, monkeypatch, capsys):
    """Point 6: a clean index with commits still ahead says so and tries the push."""
    import swarph_cli.commands.memory_sync as memory_sync

    cell = type("Cell", (), {})()
    cell.provider = "claude"
    cell.role = "t"
    cell.cwd = tmp_path
    cell.assisted_memory = {"enabled": True, "repo": "https://example.invalid/m.git"}
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("secrets/\n", encoding="utf-8")
    monkeypatch.setattr(memory_sync, "load_cell", lambda path: cell)
    monkeypatch.setattr(
        memory_sync, "get_checkpoints_config",
        lambda _cell: type("Cfg", (), {"enabled": False})(),
    )
    monkeypatch.setattr(memory_sync, "_clone_if_missing", lambda url, dest: True)
    monkeypatch.setattr(memory_sync, "_get_files_to_sync", lambda _cell: [])
    monkeypatch.setattr(memory_sync, "get_memory_repo_path", lambda _cell: repo)
    monkeypatch.setattr(memory_sync, "MEMBRANES", {})
    pushes = []

    def fake_call(runner, argv, **kwargs):
        if "push" in argv:
            pushes.append(argv)
            return subprocess.CompletedProcess(argv, 0)
        if "rev-list" in argv:
            assert "HEAD" in argv and "--remotes=origin" in argv
            assert "@{upstream}" not in " ".join(str(part) for part in argv)
            return subprocess.CompletedProcess(argv, 0, stdout="2\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(memory_sync.proc_limit, "call", fake_call)
    assert memory_sync.run_memory_sync([str(tmp_path / "cell.yaml")]) == 0
    err = capsys.readouterr().err
    assert "commits are not pushed" in err
    assert pushes


def test_helper_has_no_louder_line():
    """Point 7: the helper keeps no streak and prints no louder line."""
    source = Path(proc_limit.__file__).read_text(encoding="utf-8")
    assert "_streak" not in source
    assert "_loud" not in source
    assert "three times in a row" not in source
    assert "this tick given up" not in source


def test_restart_limit_counts_failed_and_sudo_lasts(monkeypatch):
    """Point 8: a restart limit is a failed tick. Sudo stays on the lasting list."""
    import swarph_cli.commands.monitor as monitor

    def boom(argv, **kwargs):
        assert kwargs["timeout"] == proc_limit.SYSTEMCTL_RESTART_S
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(monitor.subprocess, "run", boom)
    assert monitor._systemctl_run(["restart", "swarph-monitor@a.service"]) is None
    assert proc_limit.SYSTEMCTL_RESTART_S == 120
    spawn = (SRC / "swarph_cli/commands/spawn.py").read_text(encoding="utf-8")
    assert spawn.count(
        "lasting: sudo may ask for a password, and a limit would cut the typing off"
    ) == 2
    monitor_src = (SRC / "swarph_cli/commands/monitor.py").read_text(encoding="utf-8")
    assert "timeout=proc_limit.COMMAND_S, role=\"command\", site=\"monitor.1564\"" in monitor_src
    watchdog = (SRC / "swarph_cli/commands/watchdog.py").read_text(encoding="utf-8")
    assert watchdog.count("timeout=proc_limit.COMMAND_S") >= 2


def test_systemctl_probe_limit_does_not_crash(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(monitor.subprocess, "run", boom)
    monkeypatch.setattr(monitor, "_partition_units", lambda name: (["u.service"], []))
    cause = monitor._classify_drain_failure("cell", "absent", hb={"pid": 1})
    assert cause == "unknown"


def test_dreaming_limit_returns_4(monkeypatch, capsys, tmp_path):
    import swarph_cli.dreaming.run as dreaming

    corpus = tmp_path / "corpus"
    out = tmp_path / "out"
    corpus.mkdir()
    out.mkdir()
    monkeypatch.setattr(dreaming, "clone_corpus", lambda src, dest: {})
    monkeypatch.setattr(dreaming, "verify", lambda dest, manifest: [])

    def boom(dest):
        raise subprocess.TimeoutExpired(["git", "status"], 60)

    monkeypatch.setattr(dreaming, "organize", boom)
    rc = dreaming.main(["--corpus", str(corpus), "--out", str(out), "--no-enrich"])
    err = capsys.readouterr().err
    assert rc == 4
    assert "instrument failure" in err
    assert "the index check did not finish" in err


def test_listing_limit_skips_the_pass(monkeypatch, tmp_path, capsys):
    import swarph_cli.scripts.wake_watchdog as wake

    state = tmp_path / "state.json"
    monkeypatch.setenv("WAKE_WATCHDOG_STATE", str(state))
    monkeypatch.setenv("SWARPH_STATE_ROOT", str(tmp_path / "empty"))

    def boom(root=None):
        raise wake.ListingUnknown("ps")

    monkeypatch.setattr(wake, "_process_cmdlines", boom)
    assert wake.main(["--dry-run"]) == 0
    assert "listing unreadable; pass skipped" in capsys.readouterr().out
    assert not state.exists()


def test_proc_status_is_read_as_utf8():
    source = Path(proc_limit.__file__).read_text(encoding="utf-8")
    assert 'encoding="utf-8", errors="replace"' in source
    assert 'encoding="ascii"' not in source


def test_an_interrupt_still_reaps(monkeypatch):
    reaped = []

    def reap(proc, grace):
        reaped.append(proc.pid)

    class Proc:
        pid = 7

        def communicate(self, timeout=None, input=None):
            raise KeyboardInterrupt()

    monkeypatch.setattr(proc_limit, "_reap", reap)
    monkeypatch.setattr(proc_limit.subprocess, "Popen", lambda *args, **kwargs: Proc())
    with pytest.raises(KeyboardInterrupt):
        proc_limit._run_bounded(["echo"], timeout=1, grace=0.1)
    assert reaped == [7]


def _highlight_git(calls, pull="ok", push="ok", abort="ok"):
    seen = {"pulls": 0}

    def fake_git(repo_arg, *args, check=False):
        calls.append(args)
        if args[:1] == ("push",):
            if push == "limit":
                raise subprocess.TimeoutExpired(["git", "push"], 180)
            if push == "miss":
                return subprocess.CompletedProcess(["git", *args], 1, "", "")
        if args[:2] == ("pull", "--rebase"):
            seen["pulls"] += 1
            if pull == "limit" or (pull == "retry" and seen["pulls"] >= 2):
                raise subprocess.TimeoutExpired(["git", "pull", "--rebase"], 180)
        if args[:2] == ("rebase", "--abort") and abort == "limit":
            raise subprocess.TimeoutExpired(["git", "rebase", "--abort"], 60)
        stdout = ""
        if args[:1] == ("rev-parse",) and "--is-inside-work-tree" in args:
            stdout = "true\n"
        elif "--abbrev-ref" in args:
            stdout = "main\n"
        elif args[:1] == ("remote",):
            stdout = "https://example.invalid/timeline.git\n"
        return subprocess.CompletedProcess(["git", *args], 0, stdout, "")

    return fake_git


def test_a_hanging_pull_aborts_then_raises(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    calls = []
    monkeypatch.setattr(highlight, "_git", _highlight_git(calls, pull="limit", abort="limit"))
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        highlight.run_highlight(
            ["--local", "--cell", "t", "--timeline-dir", str(tmp_path / "timeline"), "a note"])
    assert ("rebase", "--abort") in calls
    assert not any(c and c[0] == "add" for c in calls)
    assert "pull" in caught.value.cmd


def test_a_hanging_add_undoes_then_raises(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    undone = []

    def fake_git(repo_arg, *args, check=False):
        if args[:1] == ("add",):
            raise subprocess.TimeoutExpired(["git", "add"], 60)
        if args[:1] == ("commit",):
            raise subprocess.TimeoutExpired(["git", "commit"], 60)
        stdout = ""
        if args[:1] == ("rev-parse",) and "--is-inside-work-tree" in args:
            stdout = "true\n"
        elif "--abbrev-ref" in args:
            stdout = "main\n"
        elif args[:1] == ("remote",):
            stdout = "https://example.invalid/timeline.git\n"
        elif args[:2] == ("pull", "--rebase"):
            return subprocess.CompletedProcess(["git", *args], 0, "", "")
        return subprocess.CompletedProcess(["git", *args], 0, stdout, "")

    monkeypatch.setattr(highlight, "_git", fake_git)
    monkeypatch.setattr(highlight, "_revert_append", lambda repo, line: undone.append(line))
    with pytest.raises(subprocess.TimeoutExpired):
        highlight.run_highlight(
            ["--local", "--no-push", "--cell", "t", "--timeline-dir", str(tmp_path / "timeline"), "a note"])
    assert undone


def test_a_limit_on_the_reset_still_returns(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "TIMELINE.md").write_text("base\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "TIMELINE.md")
    _git(repo, "commit", "-m", "base")
    line = "2026-12-31T00:00Z · t · extra\n"
    with (repo / "TIMELINE.md").open("a", encoding="utf-8") as fh:
        fh.write(line)
    real = highlight._git

    def wrapped(repo_arg, *args, check=False):
        if args and args[0] == "reset":
            raise subprocess.TimeoutExpired(["git", *args], 60)
        return real(repo_arg, *args, check=check)

    monkeypatch.setattr(highlight, "_git", wrapped)
    highlight._revert_append(repo, line)
    assert line not in (repo / "TIMELINE.md").read_text(encoding="utf-8")


def test_a_hanging_pull_in_the_push_retry_aborts_once(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    calls = []
    monkeypatch.setattr(
        highlight, "_git", _highlight_git(calls, pull="retry", push="miss", abort="ok"))
    with pytest.raises(subprocess.TimeoutExpired):
        highlight.run_highlight(
            ["--local", "--cell", "t", "--timeline-dir", str(tmp_path / "timeline"), "a note"])
    assert calls.count(("rebase", "--abort")) == 1
    assert calls.count(("push", "origin", "main")) == 1


def test_a_push_whose_hook_hangs_does_not_say_the_line_is_missing(tmp_path, monkeypatch, capsys):
    """The remote already has the commit while post-receive has not returned."""
    import swarph_cli.commands.highlight as highlight

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    origin = tmp_path / "origin.git"
    repo = tmp_path / "timeline"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / ".gitattributes").write_text("TIMELINE.md merge=union\n", encoding="utf-8", newline="\n")
    (repo / "TIMELINE.md").write_text("# timeline\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".gitattributes", "TIMELINE.md")
    _git(repo, "commit", "-m", "base")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "origin", "main")
    hook = origin / "hooks" / "post-receive"
    hook.write_text("#!/bin/sh\necho $$ > \"$GIT_DIR/hook.pid\"\nexec sleep 60\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    real_git = highlight._git

    def git_with_a_short_push(repo_arg, *args, check=False):
        # The push only: on a busy machine the pull before it can take seconds.
        with monkeypatch.context() as short:
            if args[0] == "push":
                short.setattr(proc_limit, "GIT_NETWORK_S", 15)
            return real_git(repo_arg, *args, check=check)

    monkeypatch.setattr(highlight, "_git", git_with_a_short_push)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            highlight.run_highlight(
                ["--local", "--cell", "t", "--timeline-dir", str(repo), "HANGMARKER"])
        err = capsys.readouterr().err
        assert "may or may not have reached the remote" in err
        assert "NOT pushed" not in err
        assert "after retries" not in err
    finally:
        pidfile = origin / "hook.pid"
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text(encoding="utf-8").strip()), signal.SIGTERM)
            except (OSError, ValueError):
                pass
    shown = subprocess.run(
        ["git", "--git-dir", str(origin), "show", "refs/heads/main:TIMELINE.md"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert shown.returncode == 0, shown.stderr
    assert "HANGMARKER" in shown.stdout


def test_a_hanging_second_pull_says_the_commit_stands(tmp_path, monkeypatch, capsys):
    import swarph_cli.commands.highlight as highlight

    calls = []
    monkeypatch.setattr(
        highlight, "_git", _highlight_git(calls, pull="retry", push="miss", abort="ok"))
    with pytest.raises(subprocess.TimeoutExpired):
        highlight.run_highlight(
            ["--local", "--cell", "t", "--timeline-dir", str(tmp_path / "timeline"), "a note"])
    err = capsys.readouterr().err
    assert "rebase failed — committed locally, NOT pushed" in err
    assert calls.count(("rebase", "--abort")) == 1
    assert calls.count(("push", "origin", "main")) == 1


def test_a_limit_on_the_diff_still_strips_the_line(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "TIMELINE.md").write_text("base\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "TIMELINE.md")
    _git(repo, "commit", "-m", "base")
    line = "2026-12-31T00:00Z · t · extra\n"
    with (repo / "TIMELINE.md").open("a", encoding="utf-8") as fh:
        fh.write(line)
    real = highlight._git

    def wrapped(repo_arg, *args, check=False):
        if args and args[0] == "diff":
            raise subprocess.TimeoutExpired(["git", *args], 60)
        return real(repo_arg, *args, check=check)

    monkeypatch.setattr(highlight, "_git", wrapped)
    highlight._revert_append(repo, line)
    assert line not in (repo / "TIMELINE.md").read_text(encoding="utf-8")


def test_an_unknown_ahead_count_still_pushes(tmp_path, monkeypatch, capsys):
    import swarph_cli.commands.memory_sync as memory_sync

    cell = type("Cell", (), {})()
    cell.provider = "claude"
    cell.role = "t"
    cell.cwd = tmp_path
    cell.assisted_memory = {"enabled": True, "repo": "https://example.invalid/m.git"}
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("secrets/\n", encoding="utf-8")
    monkeypatch.setattr(memory_sync, "load_cell", lambda path: cell)
    monkeypatch.setattr(
        memory_sync, "get_checkpoints_config",
        lambda _cell: type("Cfg", (), {"enabled": False})(),
    )
    monkeypatch.setattr(memory_sync, "_clone_if_missing", lambda url, dest: True)
    monkeypatch.setattr(memory_sync, "_get_files_to_sync", lambda _cell: [])
    monkeypatch.setattr(memory_sync, "get_memory_repo_path", lambda _cell: repo)
    monkeypatch.setattr(memory_sync, "MEMBRANES", {})
    pushes = []

    def unknown(runner, argv, **kwargs):
        if "rev-list" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no upstream")
        if "push" in argv:
            pushes.append(argv)
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(memory_sync.proc_limit, "call", unknown)
    assert memory_sync.run_memory_sync([str(tmp_path / "cell.yaml")]) == 1
    err = capsys.readouterr().err
    assert "unknown" in err
    assert pushes


def test_unit_exists_limit_is_not_absent(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(monitor.subprocess, "run", boom)
    with pytest.raises(subprocess.TimeoutExpired):
        monitor._unit_exists("swarph-monitor@c.service")


def test_unit_exists_loadstate_limit_is_not_absent(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    calls = {"n": 0}

    def run(argv, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(monitor.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        monitor._unit_exists("swarph-monitor@c.service")


def test_partition_limit_is_unknown(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    def run(argv, **kwargs):
        if "list-units" in argv:
            raise subprocess.TimeoutExpired(argv, 30)
        return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")

    monkeypatch.setattr(monitor.subprocess, "run", run)
    cause = monitor._classify_drain_failure("cell", "absent", hb={"pid": 1})
    assert cause == "unknown"


def test_unit_identity_limit_is_unknown(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    def run(argv, **kwargs):
        if "list-units" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout="other.service loaded active running\n", stderr="")
        if "is-active" in argv:
            return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(monitor.subprocess, "run", run)
    cause = monitor._classify_drain_failure("cell", "absent", hb=None)
    assert cause == "unknown"


def test_unattributable_is_active_limit_is_unknown(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(monitor.subprocess, "run", boom)
    monkeypatch.setattr(monitor, "_partition_units", lambda name: ([], ["other.service"]))
    cause = monitor._classify_drain_failure("cell", "absent", hb={"pid": 1})
    assert cause == "unknown"


def test_journal_limit_is_unknown(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    def run(argv, **kwargs):
        if "is-active" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="active\n", stderr="")
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(monitor.subprocess, "run", run)
    monkeypatch.setattr(monitor, "_partition_units", lambda name: (["u.service"], []))
    cause = monitor._classify_drain_failure("cell", "absent", hb={"pid": 1})
    assert cause == "unknown"


def test_heartbeat_limit_registers_degraded_unknown(monkeypatch, capsys, tmp_path):
    import argparse

    import swarph_cli.commands.monitor as monitor

    info = {
        "self": "lonely",
        "state_dir": str(tmp_path),
        "configured_sinks": [],
        "sinks": [],
        "pidfile_status": "absent",
        "poll_s": 30,
        "pid": None,
        "emits_heartbeat": None,
        "started_at": None,
    }
    monkeypatch.setattr(monitor, "_collect", lambda args: info)
    monkeypatch.setattr(monitor, "_register_capabilities", lambda *args: 0)

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(["systemctl"], 30)

    monkeypatch.setattr(monitor, "_classify_drain_failure", boom)
    rc = monitor._cmd_heartbeat_check(argparse.Namespace(
        self_name="lonely", stale_after_s=None, gateway="", token_file=None))
    err = capsys.readouterr().err
    assert rc == 1
    assert "DEGRADED cause=unknown" in err


def test_restart_limit_says_no_answer_yet(monkeypatch, capsys, tmp_path):
    import argparse

    import swarph_cli.commands.monitor as monitor

    monkeypatch.setattr(monitor, "_installed_build", lambda: ("0", "p", "t"))
    monkeypatch.setattr(
        monitor, "_supervised_monitor_units",
        lambda: [("alpha", "swarph-monitor@alpha.service")])
    monkeypatch.setattr(monitor.mesh, "pidfile_status", lambda path: ("stale", {}))
    monkeypatch.setattr(monitor, "_systemctl_run", lambda args: None)
    rc = monitor._cmd_reexec_on_change(argparse.Namespace(
        state_root=str(tmp_path), apply=True, stagger_s=0))
    out = capsys.readouterr().out
    assert rc == 1
    assert "no answer yet, the restart may still finish" in out
    assert "rc=1" not in out
    assert "systemctl rc=" not in out


def test_list_units_limit_says_did_not_answer(monkeypatch):
    import swarph_cli.commands.monitor as monitor

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(monitor.subprocess, "run", boom)
    with pytest.raises(RuntimeError, match="did not answer") as caught:
        monitor._supervised_monitor_units()
    assert "cannot list" not in str(caught.value)


def test_show_execstart_limit_stays_none(monkeypatch):
    """monitor.py:1871 is older than this PR. A limit still returns None."""
    import swarph_cli.commands.monitor as monitor

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(monitor.subprocess, "run", boom)
    assert monitor._peer_from_monitor_unit("swarph-monitor-bespoke.service") is None


def test_protocol_limit_finishes_like_a_failure(tmp_path, monkeypatch):
    import swarph_cli.commands.protocol_handler as ph

    calls = {"n": 0}

    def boom(runner, argv, **kwargs):
        calls["n"] += 1
        raise subprocess.TimeoutExpired(argv, 60)

    monkeypatch.setattr(ph.proc_limit, "call", boom)
    notes = []
    rc = ph.install_protocol_handler(
        applications_dir=tmp_path,
        swarph_bin="/usr/bin/swarph",
        platform_system="Linux",
        out=notes.append,
    )
    text = "\n".join(notes)
    assert rc == 0
    assert calls["n"] == 1
    assert "did not answer in time" in text
    assert "registered swarph://" in text
    assert (tmp_path / ph._DESKTOP_FILENAME).exists()

    calls["n"] = 0

    def second(runner, argv, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(argv, 0)
        raise subprocess.TimeoutExpired(argv, 60)

    monkeypatch.setattr(ph.proc_limit, "call", second)
    notes = []
    rc = ph.install_protocol_handler(
        applications_dir=tmp_path,
        swarph_bin="/usr/bin/swarph",
        platform_system="Linux",
        out=notes.append,
    )
    text = "\n".join(notes)
    assert rc == 0
    assert "update-desktop-database did not answer in time" in text
    assert "registered swarph://" in text

    notes = []
    monkeypatch.setattr(ph.proc_limit, "call", boom)
    rc = ph.status_protocol_handler(
        applications_dir=tmp_path, platform_system="Linux", out=notes.append)
    text = "\n".join(notes)
    assert rc == 0
    assert "did not answer in time" in text
    assert "unavailable" not in text

    notes = []
    rc = ph.remove_protocol_handler(
        applications_dir=tmp_path, platform_system="Linux", out=notes.append)
    text = "\n".join(notes)
    assert rc == 0
    assert "did not answer in time" in text
    assert not (tmp_path / ph._DESKTOP_FILENAME).exists()


def test_install_service_limit_returns_5(tmp_path, monkeypatch, capsys):
    import argparse

    import swarph_cli.commands.watchdog as watchdog

    unit_dir = tmp_path / "systemd"
    default_dir = tmp_path / "default"
    unit_dir.mkdir()
    default_dir.mkdir()
    monkeypatch.setattr(watchdog, "_SYSTEMD_UNIT_DIR", unit_dir)
    monkeypatch.setattr(watchdog, "_SYSTEMD_DEFAULT_DIR", default_dir)
    monkeypatch.setattr(watchdog.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.delenv("MESH_GATEWAY_TOKEN", raising=False)

    def boom(runner, argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 60)

    monkeypatch.setattr(watchdog.proc_limit, "call", boom)
    rc = watchdog.run_install_service(argparse.Namespace(cell="t", dry_run=False))
    err = capsys.readouterr().err
    assert rc == 5
    assert "did not answer in time" in err
    assert "unit files are written" in err
    assert "installed + enabled" not in err
    assert any(unit_dir.iterdir())


def test_an_unknown_spawn_is_not_counted_as_a_respawn(tmp_path, monkeypatch):
    import argparse

    import swarph_cli.commands.watchdog as watchdog

    log = tmp_path / "watchdog.log"
    args = argparse.Namespace(
        no_respawn=False, a2_respawn_window_sec=3600, a2_max_respawns=3, notify_peer=None)
    monkeypatch.setattr(watchdog, "_spawn_via_swarph", lambda role, sess: None)
    rc = watchdog._escalate_a2(
        args, {}, log, "role", "sess", tmp_path / "a1", tmp_path / "model",
        "process_dead", False)
    hist = watchdog._history_path(log, "role", "sess", "a2-respawns")
    assert rc == 4
    assert not hist.exists()
    monkeypatch.setattr(watchdog, "_spawn_via_swarph", lambda role, sess: False)
    rc = watchdog._escalate_a2(
        args, {}, log, "role", "sess", tmp_path / "a1", tmp_path / "model",
        "process_dead", False)
    assert rc == 4
    assert hist.exists()


def test_tmux_session_limit_is_not_no_session(monkeypatch):
    import swarph_cli.commands.watchdog as watchdog

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(watchdog.subprocess, "run", boom)
    assert watchdog._tmux_session_exists("sess") is None


def test_main_catches_a_limit(capsys, monkeypatch):
    import swarph_cli.main as mainmod

    def boom(argv=None):
        raise subprocess.TimeoutExpired(["git", "status"], 60)

    monkeypatch.setattr(mainmod, "_main_dispatch", boom)
    assert mainmod.main(["status"]) == 124
    assert "timed out after 60s" in capsys.readouterr().err


def test_mcp_wait_has_a_limit(monkeypatch):
    import swarph_cli.commands.identity_provision as ident

    waited = {}

    class Proc:
        def __init__(self):
            self.stdin = type("In", (), {"write": lambda *a, **k: None, "flush": lambda *a, **k: None})()
            self.stdout = iter(())

        def kill(self):
            return None

        def wait(self, timeout=None):
            waited["timeout"] = timeout
            return 0

    class Timer:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return None

        def cancel(self):
            return None

    monkeypatch.setattr(ident.subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(ident.threading, "Timer", Timer)
    with pytest.raises(ident.Refused):
        with ident._mcp(["swarph", "mcp-server"], {}):
            pass
    assert waited.get("timeout") == 5


def test_index_check_runs_by_path_without_the_package(tmp_path):
    script = SRC / "swarph_cli" / "dreaming" / "index_check.py"
    mem = tmp_path / "mem"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("# m\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if sys.platform == "win32":
        env["USERPROFILE"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-S", str(script), f"--mem-dir={mem}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, cwd=str(tmp_path),
    )
    assert proc.returncode in (0, 1)
    assert "ModuleNotFoundError" not in (proc.stderr or "")
    assert "swarph_cli" not in (proc.stderr or "")


def test_a_tick_gives_up_when_the_session_is_unknown(tmp_path, monkeypatch, capsys):
    """watchdog.py:1648. None is not a missing session, so this tick does not spawn."""
    import argparse

    import swarph_cli.commands.watchdog as watchdog

    cursor = tmp_path / "cursor.json"
    cursor.write_text("{}", encoding="utf-8")
    old = time.time() - 3600
    os.utime(cursor, (old, old))
    spawned = []
    monkeypatch.setattr(watchdog, "_process_alive", lambda *a, **k: True)
    monkeypatch.setattr(watchdog, "_gateway_unread_count", lambda *a, **k: 2)
    monkeypatch.setattr(watchdog, "_tmux_session_exists", lambda name: None)
    monkeypatch.setattr(
        watchdog, "_spawn_via_swarph",
        lambda role, sess: spawned.append((role, sess)) or True,
    )
    args = argparse.Namespace(
        cell="t136",
        cursor=str(cursor),
        tmux_session="sess",
        log=str(tmp_path / "watchdog.log"),
        threshold=60,
        pane_activity_threshold=30,
        peer=None,
        gateway="http://127.0.0.1:9",
        verbose=False,
        activity_marker=str(tmp_path / "absent-marker"),
        peer_health_poll=False,
        liveness_cmd=None,
        process_name="claude",
        no_respawn=False,
    )
    assert watchdog._run_local_check(args) == 7
    assert spawned == []
    assert "this tick given up" in capsys.readouterr().err


def test_tmux_kill_limit_is_not_a_finished_kill(monkeypatch):
    import swarph_cli.commands.watchdog as watchdog

    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(watchdog.subprocess, "run", boom)
    assert watchdog._tmux_kill_session("sess") is None


def test_tmux_new_at_its_limit_is_a_failed_spawn(monkeypatch):
    """The real spawn, with no session, and tmux new at its limit."""
    import swarph_cli.commands.watchdog as watchdog

    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        if isinstance(argv, (list, tuple)) and list(argv[:2]) == ["tmux", "has-session"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        if isinstance(argv, str) and argv.startswith("tmux new"):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 15))
        raise AssertionError(argv)

    monkeypatch.setattr(watchdog.subprocess, "run", run)
    assert watchdog._spawn_via_swarph("role", "sess") is False
    assert any(isinstance(argv, str) and argv.startswith("tmux new") for argv in seen)
    assert not any(
        isinstance(argv, (list, tuple)) and len(argv) > 1 and argv[1] == "kill-session"
        for argv in seen
    )


def test_an_unreadable_timeline_resets_and_returns(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    tl = repo / "TIMELINE.md"
    tl.write_text("base\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "TIMELINE.md")
    _git(repo, "commit", "-m", "base")
    line = "2026-12-31T00:00Z · t · extra\n"
    with tl.open("a", encoding="utf-8") as fh:
        fh.write(line)
    tl.chmod(0)
    try:
        try:
            tl.read_text(encoding="utf-8")
        except OSError:
            pass
        else:
            tl.chmod(0o644)
            tl.unlink()
            tl.mkdir()
        real = highlight._git
        resets = []

        def wrapped(repo_arg, *args, check=False):
            if args and args[0] == "reset":
                resets.append(args)
                raise subprocess.TimeoutExpired(["git", *args], 60)
            return real(repo_arg, *args, check=check)

        monkeypatch.setattr(highlight, "_git", wrapped)
        highlight._revert_append(repo, line)
        assert resets == [("reset", "-q", "--", "TIMELINE.md")]
    finally:
        if tl.is_file():
            tl.chmod(0o644)


def test_a_limit_on_show_still_strips_the_line(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    tl = repo / "TIMELINE.md"
    tl.write_text("base\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "TIMELINE.md")
    _git(repo, "commit", "-m", "base")
    line = "2026-12-31T00:00Z · t · extra\n"
    with tl.open("a", encoding="utf-8") as fh:
        fh.write(line)
    real = highlight._git
    shows = []

    def wrapped(repo_arg, *args, check=False):
        if args and args[0] == "show":
            shows.append(args)
            raise subprocess.TimeoutExpired(["git", *args], 60)
        return real(repo_arg, *args, check=check)

    monkeypatch.setattr(highlight, "_git", wrapped)
    highlight._revert_append(repo, line)
    assert shows
    assert line not in tl.read_text(encoding="utf-8")


def test_a_hanging_commit_undoes_then_raises(tmp_path, monkeypatch):
    import swarph_cli.commands.highlight as highlight

    undone = []

    def fake_git(repo_arg, *args, check=False):
        if args[:1] == ("commit",):
            raise subprocess.TimeoutExpired(["git", "commit"], 60)
        stdout = ""
        if args[:1] == ("rev-parse",) and "--is-inside-work-tree" in args:
            stdout = "true\n"
        elif "--abbrev-ref" in args:
            stdout = "main\n"
        return subprocess.CompletedProcess(["git", *args], 0, stdout, "")

    monkeypatch.setattr(highlight, "_git", fake_git)
    monkeypatch.setattr(highlight, "_revert_append", lambda repo, line: undone.append(line))
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        highlight.run_highlight(
            ["--local", "--no-push", "--cell", "t",
             "--timeline-dir", str(tmp_path / "timeline"), "a note"])
    assert undone
    assert "commit" in caught.value.cmd
    assert "add" not in caught.value.cmd


def test_a_push_at_its_limit_says_the_push_is_still_open(tmp_path, monkeypatch, capsys):
    import swarph_cli.commands.memory_sync as memory_sync

    cell = type("Cell", (), {})()
    cell.provider = "claude"
    cell.role = "t"
    cell.cwd = tmp_path
    cell.assisted_memory = {"enabled": True, "repo": "https://example.invalid/m.git"}
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("secrets/\n", encoding="utf-8")
    monkeypatch.setattr(memory_sync, "load_cell", lambda path: cell)
    monkeypatch.setattr(
        memory_sync, "get_checkpoints_config",
        lambda _cell: type("Cfg", (), {"enabled": False})(),
    )
    monkeypatch.setattr(memory_sync, "_clone_if_missing", lambda url, dest: True)
    monkeypatch.setattr(memory_sync, "_get_files_to_sync", lambda _cell: [])
    monkeypatch.setattr(memory_sync, "get_memory_repo_path", lambda _cell: repo)
    monkeypatch.setattr(memory_sync, "MEMBRANES", {})

    def limited(runner, argv, **kwargs):
        if "push" in argv:
            raise subprocess.TimeoutExpired(argv, 180)
        if "rev-list" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="1\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(memory_sync.proc_limit, "call", limited)
    with pytest.raises(subprocess.TimeoutExpired):
        memory_sync.run_memory_sync([str(tmp_path / "cell.yaml")])
    err = capsys.readouterr().err
    assert "swarph memory-sync: push is still open" in err
    assert "push is still open:" not in err
