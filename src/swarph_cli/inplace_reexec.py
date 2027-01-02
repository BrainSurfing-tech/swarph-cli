"""Card #2035 Part B: a stdio server re-execs itself in place, while idle, after a new swarph-cli install.

A Claude Code session marks a stdio MCP server that exits as failed until a human types /mcp reconnect,
so the server never exits on a new install. It replaces its own image with os.execve: same pid, same
stdio pipes, no new initialize. Probed live on Claude Code 2.1.332 and 2.1.347 (card #2035 posts 124420
and 124542): the session keeps working, and after notifications/tools/list_changed it re-lists and can
call a tool that exists only in the new image.

Why each exec is safe:

* POSIX only, and only with SWARPH_INPLACE_REEXEC=1. Default off until proven in one live session.
* The server reads fd 0 itself (LineReader). Bytes still in the pipe survive exec; bytes already read
  into a userspace buffer would not, so the exec waits for that buffer to be empty.
* Trigger: the newest source mtime under the imported swarph_cli package, by the same rule as the
  stale-resident scanner (~/tools/pack_stale_resident.py). A same-version --force reinstall counts.
* The install must settle (no newer file for SETTLE_S), then a preflight child must start the new code
  through this process's own argv and print HANDOFF_MARKER. Only code that honours the stamp below prints
  it, so an install that goes back to a version without this hand-off is refused: that image would wait
  for an initialize the host never resends. The child answers before it builds any state (no cursor, no
  lock, no second server for the cell). One attempt per install. A failed preflight or execve leaves the
  server running the old code; it never exits.
* The new image gets SWARPH_EXEC_STAMP="<pid>:<epoch>:<count>:<version>". It is honoured only when <pid>
  is this process: exec keeps the pid, and a child that inherits the env has another one. The scanner
  can read the stamp from /proc/<pid>/environ, because /proc start time does not change across exec.

CROSS-VERSION CONTRACT: the image before the exec writes the stamp and the image after reads it, and the
two are different releases. Change the stamp format or the marker only together with HANDOFF_MARKER's
version, so an image that cannot read the new form fails the preflight instead of starting confused.
"""
from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from pathlib import Path
import swarph_cli.proc_limit as proc_limit

ENV_FLAG = "SWARPH_INPLACE_REEXEC"
STAMP = "SWARPH_EXEC_STAMP"
PREFLIGHT = "SWARPH_REEXEC_PREFLIGHT"
HANDOFF_MARKER = "swarph-inplace-reexec-handoff/1"
SETTLE_S = 20.0
CHECK_S = 10.0
PREFLIGHT_TIMEOUT_S = 60.0


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return os.name == "posix" and env.get(ENV_FLAG) == "1"


def own_stamp(env=None, pid: int | None = None) -> dict | None:
    """The stamp an in-place exec gave THIS process, or None (a fresh start, or a stamp inherited from
    a parent, which carries the parent's pid)."""
    env = os.environ if env is None else env
    parts = (env.get(STAMP) or "").split(":", 3)
    if len(parts) != 4 or not parts[0].isdigit() or int(parts[0]) != (os.getpid() if pid is None else pid):
        return None
    try:
        return {"pid": int(parts[0]), "at": float(parts[1]), "count": int(parts[2]), "version": parts[3]}
    except ValueError:
        return None


def package_dir() -> Path:
    import swarph_cli
    return Path(swarph_cli.__file__).resolve().parent


def newest_source_mtime(root: Path) -> float | None:
    """Newest mtime of the package's source, by the scanner's rule: __pycache__ and .pyc/.pyo excluded,
    because importing writes them after the install. None when no source is there (mid-install)."""
    times = []
    for r, _, fs in os.walk(root):
        if "__pycache__" in r:
            continue
        for f in fs:
            if f.endswith((".pyc", ".pyo")):
                continue
            try:
                times.append(os.path.getmtime(os.path.join(r, f)))
            except OSError:  # removed while we walked: the install is still running
                return None
    return max(times) if times else None


def preflight_requested() -> bool:
    """True in the preflight child: the variable names this process's parent, so a copy that leaked
    into some other server's environment never makes a real server exit."""
    return os.environ.get(PREFLIGHT) == str(os.getppid())


def answer_preflight(verb: str) -> None:
    """The entry point's whole job in the preflight child: say this code can take the hand-off."""
    print(f"{HANDOFF_MARKER} {verb} {_installed_version()}", flush=True)


def run_preflight(argv=None, timeout: float = PREFLIGHT_TIMEOUT_S) -> tuple[bool, str]:
    """Start the new code exactly as this server was started, in preflight mode, with stdin at EOF.
    Passes only on exit 0 AND the hand-off marker: proof the new install imports through the real
    entry point and can read the stamp."""
    argv = list(sys.orig_argv if argv is None else argv)
    env = {k: v for k, v in os.environ.items() if k != STAMP}
    env[PREFLIGHT] = str(os.getpid())
    try:
        r = proc_limit.call(subprocess.run, argv, executable=sys.executable, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout, role="command", site="inplace_reexec.107")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, type(exc).__name__
    if r.returncode != 0:
        tail = (r.stderr or b"").decode("utf-8", errors="replace").strip().splitlines()[-1:]
        return False, f"exit {r.returncode}" + (f": {tail[0][:200]}" if tail else "")
    if not any(ln.startswith(HANDOFF_MARKER + " ") for ln in (r.stdout or b"").decode("utf-8", "replace").splitlines()):
        return False, "no hand-off marker: the new install cannot resume an in-place session"
    return True, ""


class InstallWatch:
    """ready() is True once per new install: newer source, settled, preflight passed."""

    def __init__(self, root: Path | None = None, *, clock=time.time, preflight=run_preflight):
        self.root = root or package_dir()
        self.clock = clock
        self.preflight = preflight
        self.baseline = newest_source_mtime(self.root) or 0.0
        self._seen: tuple[float, float] | None = None   # (newest mtime, when first seen)
        self._tried: float | None = None
        self._next_check = 0.0

    def ready(self) -> bool:
        now = self.clock()
        if now < self._next_check:
            return False
        self._next_check = now + CHECK_S
        m = newest_source_mtime(self.root)
        if m is None or m <= self.baseline or m == self._tried:
            if m is None:
                self._seen = None
            return False
        if self._seen is None or self._seen[0] != m:
            self._seen = (m, now)
            return False
        if now - self._seen[1] < SETTLE_S:
            return False
        self._tried = m
        ok, why = self.preflight()
        if not ok:
            print(f"swarph: in-place reexec skipped, preflight failed ({why}); still serving the old code",
                  file=sys.stderr, flush=True)
        return ok


class LineReader:
    """Lines from a raw fd with no hidden read-ahead, so `empty` is the truth about userspace."""

    def __init__(self, fd: int = 0):
        self.fd = fd
        self.buf = b""
        self.eof = False

    def poll(self, timeout: float) -> list[bytes]:
        """Complete non-blank lines that arrived within timeout ([] if none); sets eof at end of input."""
        if self.eof:
            return []
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return []
        chunk = os.read(self.fd, 65536)
        if not chunk:
            self.eof = True
            last, self.buf = self.buf, b""
            return [last] if last.strip() else []
        self.buf += chunk
        *lines, self.buf = self.buf.split(b"\n")
        return [ln for ln in lines if ln.strip()]

    @property
    def empty(self) -> bool:
        return not self.buf


def _installed_version() -> str:
    try:
        from importlib import metadata
        return metadata.version("swarph-cli")
    except Exception:
        return "unknown"


def exec_in_place() -> None:
    """Replace this process image: same pid, same stdio, same argv. Returns only if execve failed."""
    prev = own_stamp()
    env = dict(os.environ)
    env[STAMP] = f"{os.getpid()}:{time.time():.3f}:{(prev['count'] if prev else 0) + 1}:{_installed_version()}"
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    try:
        os.execve(sys.executable, list(sys.orig_argv), env)
    except OSError as exc:
        print(f"swarph: in-place reexec failed ({exc}); still serving the old code", file=sys.stderr, flush=True)
