"""Files of the gateway that no other account may read (card #2242)."""
from __future__ import annotations

import os
import stat
from pathlib import Path


def make_folder(path: str | os.PathLike) -> None:
    """Make a folder and what is missing above it, 0700. What exists keeps its rights."""
    for folder in reversed((Path(path), *Path(path).parents)):
        if not folder.exists():
            folder.mkdir(mode=0o700, exist_ok=True)


def prepare_database(path: str | os.PathLike) -> None:
    """Set private rights once, before the first SQLite connection.

    SQLite copies the rights of the database to new WAL and SHM files on Unix.
    Surviving ones are tightened too. Opening and closing extra descriptors
    while SQLite holds POSIX locks could release them, so do this at start-up.
    """
    path = Path(path)
    try:
        if os.name == "posix":
            _own_folder_is_private(path)
        make_folder(path.parent)
        if os.name != "posix":
            path.touch(exist_ok=True)
            return
        for suffix in ("", "-wal", "-shm"):
            _tighten(str(path) + suffix, create=not suffix)
    except (OSError, ValueError) as error:
        raise SystemExit(
            f"mesh-gateway: cannot use the database {path}: {error}\n"
            "It has to be a regular file with one name, owned by this account "
            "(docs/device-join.md, Upgrading an existing gateway)."
        ) from error


def _own_folder_is_private(path: Path) -> None:
    # Importing swarph_mesh makes ~/.swarph with the rights of the shell
    # before the gateway looks. Without a database in it nobody relies on them.
    own = Path(os.path.expanduser("~/.swarph"))
    if path.parent == own and not path.exists() and own.is_dir() and own.stat().st_uid == os.getuid():
        own.chmod(0o700)


def _tighten(name: str, create: bool) -> None:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT if create else 0)
    try:
        fd = os.open(name, flags, 0o600)
    except FileNotFoundError:
        if create:
            raise
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("not a regular file with one name")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
