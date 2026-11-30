"""Compare published archive contents of two commits in offline, rootless sandboxes."""

import hashlib
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath


def archive_inventory(path: Path) -> dict:
    members = {}

    def add(name, mode, kind, contents=None):
        name = name.rstrip("/")
        if (not name or "\\" in name or name in members or
                any(part in ("", ".", "..") for part in name.split("/"))):
            raise ValueError("unsafe or duplicate archive member")
        members[name] = (kind, mode & 0o7777, hashlib.sha256(contents).digest() if contents is not None else None)

    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                mode = entry.external_attr >> 16
                if stat.S_IFMT(mode) not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG):
                    raise ValueError("unsupported wheel member")
                add(entry.filename, mode, "dir" if entry.is_dir() else "file",
                    None if entry.is_dir() else archive.read(entry))
        for name, (kind, _, _) in list(members.items()):
            if kind == "file" and re.fullmatch(r"[^/]+\.dist-info/RECORD", name):
                del members[name]
    else:
        with tarfile.open(path, "r:gz") as archive:
            for entry in archive:
                if not (entry.isdir() or entry.isfile()):
                    raise ValueError("unsupported sdist member")
                add(entry.name, entry.mode, "dir" if entry.isdir() else "file",
                    archive.extractfile(entry).read() if entry.isfile() else None)
    if not members:
        raise ValueError("empty archive")
    return members


def compare_outputs(approved_dir: Path, merged_dir: Path) -> list[str]:
    differences = []
    for label, glob in (("sdist", "*.tar.gz"), ("wheel", "*.whl")):
        approved = list(approved_dir.glob(glob))
        merged = list(merged_dir.glob(glob))
        if any(len(paths) != 1 or paths[0].is_symlink() or not paths[0].is_file()
               for paths in (approved, merged)):
            differences.append(f"{label}: expected one regular archive on each side")
            continue
        if approved[0].name != merged[0].name:
            differences.append(f"{label}: filename differs")
        left, right = archive_inventory(approved[0]), archive_inventory(merged[0])
        differences.extend(f"{label}:{name}" for name in sorted(left.keys() | right.keys())
                           if left.get(name) != right.get(name))
    return differences


_BUILD = """
import os
import subprocess
import sys
import tarfile
from pathlib import Path

def build(kind):
    subprocess.run([sys.executable, "-I", "-c",
                    f"from setuptools import build_meta; build_meta.build_{kind}('/out')"],
                   check=True)

os.mkdir("/tmp/src")
os.chdir("/tmp/src")
with tarfile.open("/source.tar") as src:
    src.extractall(filter="data")
build("sdist")
with tarfile.open(next(Path("/out").glob("*.tar.gz"))) as sdist:
    sdist.extractall("/tmp/sdist", filter="data")
roots = list(Path("/tmp/sdist").iterdir())
if len(roots) != 1 or not roots[0].is_dir():
    raise ValueError("expected one sdist root")
os.chdir(roots[0])
build("wheel")
"""


def build_at(oid: str, root: Path) -> Path:
    names = subprocess.check_output(["git", "ls-tree", "-rz", "--name-only", oid])
    if any(PurePosixPath(name).name == ".gitattributes" for name in names.decode(
            "utf-8", errors="surrogateescape").split("\0") if name):
        raise ValueError("cannot verify git archive attributes")
    root.mkdir()
    source = root / "source.tar"
    with source.open("wb") as out:
        subprocess.run(["git", "-c", "core.attributesFile=/dev/null", "archive", "--format=tar", oid],
                       env={**os.environ, "GIT_ATTR_NOSYSTEM": "1"}, stdout=out, check=True)
    output = root / "dist"
    output.mkdir()
    # Package builds may execute code. Never give them the checkout, credentials or network.
    command = [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
        "--new-session", "--die-with-parent", "--clearenv",
        "--ro-bind", "/usr/bin", "/usr/bin", "--ro-bind", "/usr/lib", "/usr/lib",
        "--ro-bind-try", "/usr/lib64", "/usr/lib64", "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--ro-bind", str(source), "/source.tar", "--bind", str(output), "/out",
        "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "LC_ALL", "C.UTF-8", "--setenv", "SOURCE_DATE_EPOCH", "315532800",
        "--", "/usr/bin/python3", "-I", "-c", _BUILD,
    ]
    try:
        subprocess.run(command, check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"offline build failed for {oid} ({type(exc).__name__}); requires bubblewrap and system setuptools/wheel") from None
    return output


def main(approved: str, merged: str) -> int:
    if not all(re.fullmatch("[0-9a-f]{40}", oid) for oid in (approved, merged)):
        raise ValueError("expected two full commit IDs")
    attrs = subprocess.check_output(["git", "rev-parse", "--git-path", "info/attributes"], text=True).strip()
    if Path(attrs).exists():
        raise ValueError("cannot verify git archive attributes")
    result = subprocess.run([
        "git", "diff", "--quiet", "--no-ext-diff", approved, merged, "--",
        ".github/workflows/pypi-publish.yml", "pyproject.toml", "setup.py", "setup.cfg", "MANIFEST.in",
    ]).returncode
    if result:
        raise ValueError("publishing workflow or package build configuration differs or is unreadable")
    with tempfile.TemporaryDirectory(prefix="swarph-release-compare-") as scratch:
        root = Path(scratch)
        differences = compare_outputs(build_at(approved, root / "approved"),
                                      build_at(merged, root / "merged"))
    for member in differences:
        print(f"artifact difference: {member!r}", file=sys.stderr)
    if not differences:
        print("approved and merged sdist/wheel members match (excluding wheel RECORD)", file=sys.stderr)
    return bool(differences)


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (TypeError, ValueError, OSError, tarfile.TarError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        print(f"could not verify release artifacts: {exc}", file=sys.stderr)
        sys.exit(2)
