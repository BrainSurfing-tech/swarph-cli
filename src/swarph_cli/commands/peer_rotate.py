"""Commander-operated rotation. A lost response must never be retried automatically."""
import argparse
from contextlib import contextmanager, ExitStack
import os
import re
import stat
import sys

from .join import _gateway, _request
from ..gateway_default import env_gateway


class Refused(Exception):
    """Fixed public diagnostic; never populate from a transport or OS exception."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unrecognized argv, which may contain a credential.
        raise Refused("invalid arguments: --token-file FILE required; argv credentials refused")


@contextmanager
def _parent(path):
    if not path or path.endswith("/") or ".." in path.split("/") or path.split("/")[-1] in (".", ".."):
        raise Refused("invalid file path")
    path = path if path.startswith("/") else os.path.join(os.getcwd(), path)
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if not parts:
        raise Refused("file name required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for i in range(len(parts)):
            st = os.fstat(fd)
            if st.st_uid not in (0, os.geteuid()) or st.st_mode & 0o022:
                raise Refused("untrusted directory owner or permissions")
            if i == len(parts) - 1:
                if st.st_mode & 0o077:
                    raise Refused("file parent must be private")
                yield fd, parts[-1]
            else:
                child = os.open(parts[i], flags, dir_fd=fd)
                os.close(fd)
                fd = child
    finally:
        os.close(fd)


def _credential(path):
    with _parent(path) as (parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid not in (0, os.geteuid())
                    or st.st_mode & 0o077 or not 0 < st.st_size <= 4096):
                raise Refused("unsafe credential file")
            raw = os.read(fd, 4097)
            if len(raw) != st.st_size:
                raise Refused("credential file changed during read")
        finally:
            os.close(fd)
    if len(raw) > 4096 or not re.fullmatch(rb"[!-~]+\n?", raw):
        raise Refused("invalid credential file")
    return raw.rstrip(b"\n").decode("ascii")


def _identity(url, token):
    code, body, _ = _request(url, "GET", "/whoami", token=token)
    name, gen = body.get("peer"), body.get("key_generation")
    if (code != 200 or body.get("regime") != "per_peer_token" or not _peer(name)
            or name == token or type(gen) is not int or gen < 1):
        raise Refused("could not verify peer identity")
    return name, gen


def _peer(name):
    return isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,62}[a-z0-9]", name)


def _rotate(args, url, operator):
    if not _peer(args.name) or args.expected_gen < 1 or (args.witness_dm_id is not None and args.witness_dm_id < 1):
        raise Refused("invalid peer, generation or witness")
    recovery = (f"rotation delivery uncertain: GET /peers/{args.name}/generations with commander authority, "
                "then rotate again at max_live with a FRESH --out")
    with _parent(args.out) as (parent, name), ExitStack() as stack:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=parent)
        stack.callback(os.close, fd)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            os.unlink(name, dir_fd=parent)
            raise
        try:
            code, body, _ = _request(url, "POST", f"/peers/{args.name}/rotate",
                                     {"expected_key_generation": args.expected_gen,
                                      "witness_dm_id": args.witness_dm_id}, operator)
            if 400 <= code < 500:
                os.unlink(name, dir_fd=parent)
                raise Refused(f"gateway refused rotation (HTTP {code})")
            token, gen = body.get("token"), body.get("key_generation")
            if (code != 200 or body.get("name") != args.name or type(gen) is not int or gen <= args.expected_gen
                    or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,4096}", token)):
                raise Refused(recovery)
            data = (token + "\n").encode("ascii")
            while data:
                n = os.write(fd, data)
                if n <= 0:
                    raise OSError
                data = data[n:]
            os.fsync(fd)
            os.fsync(parent)
        except Refused:
            raise
        except Exception:
            pass
        else:
            try:
                if _identity(url, token) == (args.name, gen):
                    print(f"{args.out} generation {gen}")
                    return 0
            except Exception:
                pass
            raise Refused("saved, not verified: run swarph mesh whoami --token-file <out> before any re-rotate")
    raise Refused(recovery)


def run(argv):
    verb = argv[0]
    p = Parser(prog=f"swarph mesh {verb}", allow_abbrev=False)
    p.add_argument("--token-file", required=True)
    p.add_argument("--gateway", default=env_gateway())
    if verb == "rotate":
        p.add_argument("name")
        p.add_argument("--expected-gen", type=int, required=True)
        p.add_argument("--out", required=True)
        p.add_argument("--witness-dm-id", type=int)
    try:
        args = p.parse_args(argv[1:])
        if os.name != "posix":
            raise Refused("POSIX descriptor custody required; native Windows unsupported")
        if "MESH_GATEWAY_TOKEN" in os.environ:
            raise Refused("MESH_GATEWAY_TOKEN refused: use --token-file only")
        url, _ = _gateway(args.gateway)
        token = _credential(args.token_file)
        if verb == "rotate":
            return _rotate(args, url, token)
        peer, gen = _identity(url, token)
        print(f"{peer} generation {gen}")
        return 0
    except Refused as exc:
        print(str(exc), file=sys.stderr)
    except Exception:
        print("private file or gateway unavailable; operation refused", file=sys.stderr)
    return 2
