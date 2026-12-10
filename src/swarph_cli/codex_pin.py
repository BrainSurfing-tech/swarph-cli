"""The per-cell hand-off from spawn to the monitor; never a source of resume policy."""

import os
import stat

from swarph_cli.cell import CellError, _atomic_write_text, session_state_path
from swarph_shared.cell import validate_uuid_str


def publish(role, sid):
    path = session_state_path(role).with_suffix(".codex-pin")
    if sid is None:
        path.unlink(missing_ok=True)
        return
    sid = validate_uuid_str(sid)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic_write_text(path, sid + "\n")  # mkstemp (0600), fsync, replace


def resolve(role):
    path = session_state_path(role).with_suffix(".codex-pin")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise CellError(f"no codex pin for {role}: the next 'swarph spawn {role}' "
                        "that resumes a session writes it") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (os.name == "posix" and
                (st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600)):
            raise CellError(f"invalid codex pin for {role}: expected a private, cell-owned file")
        raw = os.read(fd, 39)
    finally:
        os.close(fd)
    try:
        value = raw.decode("ascii").removesuffix("\n").removesuffix("\r")
        if validate_uuid_str(value) == value:
            return value
    except ValueError:
        pass
    raise CellError(f"malformed codex pin for {role}: expected one UUID")
