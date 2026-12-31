"""Actual liveness PROBE for a pinned session's holder (spec §4.4b).

THE root rule (project_pain memory feedback_probe_liveness_not_stale_proxy + spec):
liveness is PROBED, never inferred from a stored proxy. `swarph cell verify` calls
probe_holder_liveness() against the manifest's live_pin_holder so a holder that
CRASHED without clearing its pin (the poison-pin — exactly the failure this primitive
exists to fix) reads as DEAD and the stale pin is cleared, NOT as a permanent block.

Holder = a tmux session name (the cell's tmux_session / role). Live iff the session
exists AND at least one of its pane processes is alive.
"""
from __future__ import annotations

import os
import subprocess
from typing import List, Optional
import swarph_cli.proc_limit as proc_limit


def _tmux_has_session(holder: str) -> Optional[bool]:
    """True, False, or None when the probe hit its limit."""
    try:
        return proc_limit.call(subprocess.run, 
            ["tmux", "has-session", "-t", holder],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
         timeout=proc_limit.LOOP_S, role="loop", site="liveness.21").returncode == 0
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.SubprocessError):
        return False


def _pane_pids(holder: str) -> Optional[List[int]]:
    """Pane pids, an empty list when the session has none, or None on a limit."""
    try:
        out = proc_limit.call(subprocess.run, 
            ["tmux", "list-panes", "-t", holder, "-F", "#{pane_pid}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
         timeout=proc_limit.LOOP_S, role="loop", site="liveness.31")
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    pids: List[int] = []
    for line in out.stdout.split():
        try:
            pids.append(int(line))
        except ValueError:
            continue
    return pids


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except OSError:
        return False
    return True


def probe_holder_liveness(holder: Optional[str]) -> Optional[bool]:
    """True alive, False dead, None when a probe hit its limit.

    None is not dead: the caller must not clear a pin or allow a second resume.
    """
    if not holder:
        return False
    has = _tmux_has_session(holder)
    if has is None:
        return None
    if not has:
        return False
    pids = _pane_pids(holder)
    if pids is None:
        return None
    if not pids:
        return False
    return any(_process_alive(pid) for pid in pids)
