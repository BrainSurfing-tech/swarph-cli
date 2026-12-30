"""Time limits for subprocess calls. Card #136.

A loop gives the tick up and tries again. A command a person or a cell
started ends with a sentence and a non-zero status. Git writes run in
their own process group, not a new session, so a timeout can signal the
hook as well as git. A plain timeout sends SIGKILL only to the direct
child and leaves ``index.lock``. The controlling terminal stays, so a
password question on /dev/tty still works.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

from swarph_cli.console_safe import print_safe

# Long enough that a loaded machine or a slow link still finishes.
# A child that never answers returns inside this bound.
LOOP_S = 30
COMMAND_S = 60
GIT_LOCAL_S = 60
GIT_NETWORK_S = 180
GROUP_GRACE_S = 3

_streak: dict[str, int] = {}
_loud: set[str] = set()


def command_text(argv) -> str:
    if isinstance(argv, (str, bytes)):
        return argv.decode("utf-8", "replace") if isinstance(argv, bytes) else argv
    try:
        return " ".join(str(part) for part in argv)
    except TypeError:
        return repr(argv)


def command_sentence(argv, seconds) -> str:
    return f"{command_text(argv)} timed out after {seconds}s and did not finish."


def note_loop_timeout(site: str, argv, seconds, *, file=None) -> None:
    """One line each time. The third in a row is also louder, and only once."""
    cmd = command_text(argv)
    out = sys.stderr if file is None else file
    print_safe(
        f"timeout: {cmd} after {seconds}s; this tick given up",
        file=out, flush=True,
    )
    count = _streak.get(site, 0) + 1
    _streak[site] = count
    if count >= 3 and site not in _loud:
        _loud.add(site)
        print_safe(f"TIMEOUT: {cmd} three times in a row", file=out, flush=True)


def note_loop_ok(site: str) -> None:
    _streak.pop(site, None)
    _loud.discard(site)


def _real_subprocess_run(runner) -> bool:
    """True only for the real ``subprocess.run``.

    A test patch hands in a mock. That mock must still be the thing that
    runs, with the timeout keyword, or the patch never sees the call.
    """
    return (
        getattr(runner, "__module__", None) == "subprocess"
        and getattr(runner, "__name__", None) == "run"
    )


def _popen_kwargs(kwargs: dict) -> tuple[dict, object]:
    popped = dict(kwargs)
    popped.pop("check", None)
    popped.pop("timeout", None)
    data = popped.pop("input", None)
    if popped.pop("capture_output", False):
        popped.setdefault("stdout", subprocess.PIPE)
        popped.setdefault("stderr", subprocess.PIPE)
    # New process group, same session: killpg reaches the hook, and
    # /dev/tty still answers a password question.
    popped["process_group"] = 0
    return popped, data


def _descendants(pid: int) -> list[int]:
    """Children of ``pid``, including ones git moved into another group.

    Read the tree before signalling. Once the direct child exits, a hook
    is reparented and its parent pointer is gone.
    """
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            status = open(f"/proc/{entry}/status", encoding="ascii").read()
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            continue
        ppid = None
        for line in status.splitlines():
            if line.startswith("PPid:"):
                ppid = int(line.split()[1])
                break
        if ppid is not None:
            children.setdefault(ppid, []).append(int(entry))
    found: list[int] = []
    stack = [pid]
    while stack:
        current = stack.pop()
        for child in children.get(current, []):
            found.append(child)
            stack.append(child)
    return found


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _reap_group(proc: subprocess.Popen, grace: float) -> None:
    # Snapshot first. git puts a hook in the terminal's foreground group
    # when stdin is a tty, so killpg on git alone leaves the hook behind.
    pids = [proc.pid, *_descendants(proc.pid)]
    for pid in pids:
        _signal(pid, signal.SIGTERM)
    try:
        proc.communicate(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None:
        pids.extend(_descendants(proc.pid))
    for pid in dict.fromkeys(pids):
        _signal(pid, signal.SIGKILL)
    try:
        proc.communicate(timeout=1)
    except subprocess.TimeoutExpired:
        _signal(proc.pid, signal.SIGKILL)
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass


def _run_group(argv, *, timeout, grace, **kwargs):
    check = kwargs.get("check", False)
    popen_kwargs, data = _popen_kwargs(kwargs)
    proc = subprocess.Popen(argv, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(input=data, timeout=timeout)
    except subprocess.TimeoutExpired:
        _reap_group(proc, grace)
        raise
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, argv, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def call(runner, argv, *, timeout, role="command", site=None, group=False,
         grace=GROUP_GRACE_S, **kwargs):
    """Run ``argv`` through ``runner`` (the module's own ``subprocess.run``).

    ``runner`` is passed in so a test that patches ``module.subprocess.run``
    still sees the call. On expiry the line is logged and the expiry is
    raised again, so the caller's own handler still chooses the tick.
    ``group`` is for git writes: SIGTERM the process group, wait, then SIGKILL.
    """
    where = site or command_text(argv)
    try:
        if group and _real_subprocess_run(runner):
            completed = _run_group(argv, timeout=timeout, grace=grace, **kwargs)
        else:
            completed = runner(argv, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        if role == "loop":
            note_loop_timeout(where, argv, timeout)
        else:
            print_safe(command_sentence(argv, timeout), file=sys.stderr, flush=True)
        raise
    if role == "loop":
        note_loop_ok(where)
    return completed
