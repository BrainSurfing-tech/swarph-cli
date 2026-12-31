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


def _git(repo: Path, *args: str, check: bool = True):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check, capture_output=True, text=True,
    )


def test_hung_commit_a_clears_the_lock_and_the_child(tmp_path):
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
    (repo / "f").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "f")
    _git(repo, "commit", "-m", "init")
    (repo / "f").write_text("y\n", encoding="utf-8")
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
    with pytest.raises(subprocess.TimeoutExpired):
        proc_limit.call(
            _REAL_RUN,
            ["git", "-C", str(repo), "commit", "-a", "-m", "x"],
            timeout=3, role="command", grace=1, check=True,
        )
    assert not (repo / ".git" / "index.lock").exists()
    assert pidfile.exists()
    assert not _alive(int(pidfile.read_text(encoding="utf-8").strip()))
    (repo / "g").write_text("z\n", encoding="utf-8")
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
    assert killed[1][1] == proc_limit.signal.SIGKILL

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
    assert watchdog._spawn_via_swarph("role", "sess") is False
    assert started == []
    assert "this tick given up" in capsys.readouterr().err

    monkeypatch.setattr(watchdog, "_tmux_session_exists", lambda name: True)
    monkeypatch.setattr(watchdog, "_tmux_kill_session", lambda name: None)
    assert watchdog._spawn_via_swarph("role", "sess") is False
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


def test_highlight_push_limit_is_not_retried(tmp_path, monkeypatch):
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
    assert monitor._systemctl_run(["restart", "swarph-monitor@a.service"]) == 1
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
    monkeypatch.setattr(monitor, "_partition_units", lambda name: (["u.service"], ["other.service"]))
    cause = monitor._classify_drain_failure("cell", "absent", hb={"pid": 1})
    assert cause == "supervisor_absent"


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


def _commit_message(repo: Path, rev: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%B", rev],
        check=False, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout


def test_head_carries_the_card_trailer():
    """Point 10: the head commit names the card and the cell.

    A pull-request checkout is a merge of that head into the base. The
    trailer is on the branch head, which is the merge's second parent.
    """
    repo = Path(__file__).resolve().parents[1]
    message = _commit_message(repo, "HEAD")
    if "Swarph-Card:" not in message:
        message = _commit_message(repo, "HEAD^2")
    assert "Swarph-Card: #136" in message
    assert "Swarph-Cell: grok-researcher" in message
