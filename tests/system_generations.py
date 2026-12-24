"""Whether this machine can commit a usage generation, asked of the system.

A directory is opened and fsynced, and a POSIX file lock is taken and
released. The product's ``generations_supported()`` is not consulted.
"""
from __future__ import annotations

import os
import shutil
import tempfile


def system_provides_generations() -> bool:
    """True when a folder can be opened and fsynced and a file lock works."""
    cached = getattr(system_provides_generations, "_answer", None)
    if cached is not None:
        return cached
    answer = _probe()
    system_provides_generations._answer = answer
    return answer


def _probe() -> bool:
    try:
        import fcntl
    except ImportError:
        return False
    if not hasattr(os, "O_DIRECTORY"):
        return False
    directory = tempfile.mkdtemp(prefix="gen-probe-")
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        handle = open(os.path.join(directory, "lock"), "a+b")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(directory, ignore_errors=True)
