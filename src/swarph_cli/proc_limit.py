"""Time limits for subprocess calls. Card #136.

After a limit the child is asked to end, and killed five seconds later.
Descendants get the same ask, read from /proc or, on a Mac, from ps. On
Windows only the child is signalled. The clean-up itself does not raise.
main() prints the one sentence. A loop decides its own tick.
"""

from __future__ import annotations

import os
import signal
import subprocess

# Long enough that a loaded machine or a slow link still finishes.
LOOP_S = 30
COMMAND_S = 60
GIT_LOCAL_S = 60
GIT_NETWORK_S = 180
GROUP_GRACE_S = 5
SYSTEMCTL_RESTART_S = 120
# A command that hit its limit. Dreaming maps this to its own instrument code.
LIMIT_RC = 124


def command_text(argv) -> str:
    if isinstance(argv, (str, bytes)):
        return argv.decode("utf-8", "replace") if isinstance(argv, bytes) else argv
    try:
        return " ".join(str(part) for part in argv)
    except TypeError:
        return repr(argv)


def command_sentence(argv, seconds) -> str:
    try:
        shown = int(round(float(seconds)))
    except (TypeError, ValueError):
        shown = seconds
    return f"{command_text(argv)} timed out after {shown}s and did not finish."


def command_is_git(argv) -> bool:
    text = command_text(argv).strip()
    if not text:
        return False
    return text.split(None, 1)[0] == "git"


def _real_subprocess_run(runner) -> bool:
    """True only for the real ``subprocess.run``. A test patch stays the runner."""
    return (
        getattr(runner, "__module__", None) == "subprocess"
        and getattr(runner, "__name__", None) == "run"
    )


def _proc_tree() -> bool:
    try:
        return os.path.isdir("/proc")
    except OSError:
        return False


def _pairs() -> list[tuple[int, int]]:
    """(pid, parent) of every process: from /proc, else from ps (macOS), else none (Windows)."""
    if _proc_tree():
        pairs = []
        for entry in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{entry}/status", encoding="utf-8", errors="replace") as fh:
                    pairs.append((int(entry), int(fh.read().split("\nPPid:", 1)[1].split()[0])))
            except (OSError, IndexError, ValueError):  # it ended while we looked
                continue
        return pairs
    if os.name == "nt":
        return []
    listed = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=True,
                            encoding="utf-8", errors="replace", timeout=GROUP_GRACE_S).stdout
    return [(int(pid), int(parent)) for pid, parent in map(str.split, listed.splitlines())]


def _descendants(pid: int) -> list[int]:
    """Children of ``pid``, read before the direct child is asked to end.

    Any error is an empty list, never a raise.
    """
    children: dict[int, list[int]] = {}
    try:
        for child, parent in _pairs():
            if child > 1 and child != os.getpid():  # 0 and below are whole groups to os.kill
                children.setdefault(parent, []).append(child)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    found: list[int] = []
    stack = [pid]
    seen = {pid}
    while stack:
        current = stack.pop()
        for child in children.get(current, ()):
            if child in seen:
                continue
            seen.add(child)
            found.append(child)
            stack.append(child)
    return found


def _end(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        return


def _reap(proc: subprocess.Popen, grace: float) -> None:
    """Ask, wait, then kill. Never raises. Does not remove index.lock."""
    try:
        pids = [proc.pid]
        try:
            pids.extend(_descendants(proc.pid))
        except Exception:
            pass
        for pid in pids:
            _end(pid, signal.SIGTERM)
        try:
            proc.communicate(timeout=grace)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                pids.extend(_descendants(proc.pid))
            except Exception:
                pass
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        for pid in dict.fromkeys(pids):
            _end(pid, sigkill)
        try:
            proc.communicate(timeout=1)
        except Exception:
            pass
    except Exception:
        return


def _popen_kwargs(kwargs: dict) -> tuple[dict, object]:
    popped = dict(kwargs)
    popped.pop("check", None)
    popped.pop("timeout", None)
    popped.pop("group", None)
    data = popped.pop("input", None)
    if data is not None:
        popped.setdefault("stdin", subprocess.PIPE)
    if popped.pop("capture_output", False):
        popped.setdefault("stdout", subprocess.PIPE)
        popped.setdefault("stderr", subprocess.PIPE)
    return popped, data


def _run_bounded(argv, *, timeout, grace, **kwargs):
    check = kwargs.get("check", False)
    popen_kwargs, data = _popen_kwargs(kwargs)
    proc = subprocess.Popen(argv, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(input=data, timeout=timeout)
    except BaseException:
        _reap(proc, grace)
        raise
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, argv, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def call(runner, argv, *, timeout, role="command", site=None,
         grace=GROUP_GRACE_S, **kwargs):
    """Run ``argv`` through ``runner`` and raise again on a limit.

    Nothing is printed here. ``role`` and ``site`` stay so a loop can name
    its own tick. ``group`` is ignored: there is no process group.
    """
    del role, site
    kwargs.pop("group", None)
    if timeout is None:
        raise TypeError("a subprocess limit is required")
    if _real_subprocess_run(runner):
        return _run_bounded(argv, timeout=timeout, grace=grace, **kwargs)
    return runner(argv, timeout=timeout, **kwargs)
