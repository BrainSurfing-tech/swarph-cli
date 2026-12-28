"""``swarph redact FILE`` (card #470): clean one text file before it is shared.

The commit scanner never sees a handoff note, a retro or a pasted log. This verb runs the
same redactor as outgoing messages over one file. No output, message or temporary file
holds a value that was cut.
"""
from __future__ import annotations

import argparse
import os
import re
import stat
import sys
import tempfile
from collections import Counter

from swarph_cli.redact import _PEM_RE, redact_text_forced

_MARKER_RE = re.compile(r"\[REDACTED:([A-Z0-9_:]+)\]")
_PEM_MARKER = "[REDACTED:PEM_PRIVATE_KEY]"
_MAX_PASSES = 10


class _Refused(Exception):
    """A reason to stop. Its text must never hold file content."""


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="swarph redact",
        description=(
            "Clean secrets out of one UTF-8 text file before you share it. "
            "Prints the cleaned text; the file stays as it is."
        ),
        epilog=(
            "exit codes: 0 done (or --check found nothing), 1 --check found something, "
            "2 refused, file unchanged. "
            "Read the result before you share it. A random token without a known prefix or a key "
            "name can stay: about 1 in 200 if it stands alone, 1 in 5 after a '/' or before a "
            "padding '=', and every one in a URL path, before a file ending such as '.json', or "
            "after an unclosed '[REDACTED:' marker. "
            "A value typed as the name in a marker, [REDACTED:CUSTOM:HUNTER2], is not found. "
            "A value that was already shared must be replaced, not only cut. "
            "--in-place is for a file and a folder that nobody else writes at that moment. Just "
            "before the replacement it looks once more whether size, time, mode, owner, group or "
            "number of links changed, and refuses then; that is a last look and no lock. It does "
            "not keep ACLs and extended attributes. Do not use it as root in a folder that "
            "others can write."
        ),
    )
    p.add_argument("file", help="the text file to clean; no symlink, no folder")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="print only class and line number of each find; exit 1 if there is one")
    mode.add_argument("--in-place", action="store_true",
                      help="replace the file in one step and keep its mode, owner and group; "
                           "only while nobody else writes the file or its folder")
    return p


def _identity(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode, st.st_uid, st.st_gid,
            st.st_nlink)


def _lstat_regular(path: str) -> os.stat_result:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise _Refused("no such file") from None
    if stat.S_ISLNK(st.st_mode):
        raise _Refused("is a symlink; name the file it points to")
    if stat.S_ISDIR(st.st_mode):
        raise _Refused("is a folder")
    if not stat.S_ISREG(st.st_mode):
        raise _Refused("is not a regular file")
    return st


def _read(path: str) -> tuple[str, os.stat_result]:
    before = _lstat_regular(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as fh:
        st = os.fstat(fh.fileno())
        if (st.st_dev, st.st_ino) != (before.st_dev, before.st_ino):
            raise _Refused("was replaced while it was read; run it again")
        raw = fh.read()
    try:
        # Not the stat of the open file: on Windows its mode differs for a .cmd or .exe.
        return raw.decode("utf-8"), before
    except UnicodeDecodeError:
        raise _Refused("is not UTF-8 text") from None


def _clean(text: str) -> str:
    """Redact until nothing changes, so that a second run finds nothing to do."""
    for _ in range(_MAX_PASSES):
        try:
            out = redact_text_forced(text, caller="redact-file") or ""
        except (ValueError, TypeError, re.error):
            # The error of a broken custom rule quotes the rule. Do not pass it on.
            raise _Refused("not cleaned: SWARPH_REDACT_CUSTOM_RULES cannot be used") from None
        if out == text:
            return out
        text = out
    raise _Refused(f"not cleaned: still changing after {_MAX_PASSES} passes")


def _classes(text: str) -> Counter:
    return Counter(_MARKER_RE.findall(text))


def _finds(text: str, cleaned: str) -> list[tuple[int | None, str]]:
    """(line, class) of each value that is cut; line None if it cannot be told."""
    # A private key is the only built-in class that spans lines. Cut it first and leave its
    # line breaks, so that line N of the result is line N of the file.
    flat = _clean(_PEM_RE.sub(lambda m: _PEM_MARKER + "\n" * m.group().count("\n"), text))
    old, new = text.split("\n"), flat.split("\n")
    finds: list[tuple[int | None, str]] = []
    if len(old) == len(new):  # else a custom rule took a line break
        for number, (was, now) in enumerate(zip(old, new), 1):
            if was != now:
                finds += [(number, name) for name in (_classes(now) - _classes(was)).elements()]
    return finds or [(None, name) for name in (_classes(cleaned) - _classes(text)).elements()]


def _replace(path: str, text: str, st: os.stat_result) -> None:
    """Put text in place of the file in one step, or leave the old file whole.

    Only for a file and a folder that nobody else writes: the comparison before os.replace is
    a last look, no lock.
    """
    if st.st_nlink > 1:
        raise _Refused("has another name (hard link) that would keep the old text")
    fd, tmp = tempfile.mkstemp(prefix=".swarph-redact-", suffix=".tmp",
                               dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        if hasattr(os, "chown"):
            new = os.stat(tmp)
            if (new.st_uid, new.st_gid) != (st.st_uid, st.st_gid):
                try:
                    os.chown(tmp, st.st_uid, st.st_gid)
                except OSError:
                    raise _Refused("its owner or group cannot be kept; run this as its owner") from None
        os.chmod(tmp, stat.S_IMODE(st.st_mode))
        if _identity(_lstat_regular(path)) != _identity(st):
            raise _Refused("was changed while it was cleaned; run it again")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.chmod(tmp, 0o600)  # Windows does not delete a read-only file
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_stdout(text: str) -> None:
    """The exact bytes: the text layer would turn \\n into \\r\\n on Windows."""
    sys.stdout.flush()
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(text)
    else:
        buffer.write(text.encode("utf-8"))
    sys.stdout.flush()


def run_redact(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    try:
        text, st = _read(args.file)
        cleaned = _clean(text)
        if args.check:
            if cleaned == text:
                return 0
            for line, name in _finds(text, cleaned):
                print(f"line {'?' if line is None else line}: {name}")
            return 1
        if not args.in_place:
            _write_stdout(cleaned)
            return 0
        if cleaned == text:
            print("swarph redact: nothing found, file unchanged", file=sys.stderr)
            return 0
        _replace(args.file, cleaned, st)
    except _Refused as exc:
        print(f"swarph redact: {args.file}: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:  # the reader of the pipe has gone, e.g. `| head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 2
    except OSError as exc:
        print(f"swarph redact: {args.file}: {exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 2
    count = sum((_classes(cleaned) - _classes(text)).values())
    print(f"swarph redact: {count} cut, file replaced", file=sys.stderr)
    return 0
