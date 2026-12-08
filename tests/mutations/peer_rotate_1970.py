"""Run fixture-only single mutations in a disposable copy of this checkout."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

TARGET = "src/swarph_cli/commands/peer_rotate.py"
CASES = (
    ("default argparse error", "raise CredentialArgumentError(REFUSAL) from None", "super().error(message)", "test_dispatch_refuses_without_echo"),
    ("reject trusted root ownership", "if st.st_uid not in (0, os.geteuid()) or", "if st.st_uid != os.geteuid() or", "test_root_and_caller_owned_dirs_accepted"),
    ("ancestor owner", "if st.st_uid not in (0, os.geteuid()) or st.st_mode & 0o022:", "if st.st_mode & 0o022:", "test_walk[foreign-output]"),
    ("ancestor permissions", "or st.st_mode & 0o022:", ":", "test_walk[group-write-output]"),
    ("sticky is not an exception", "or st.st_mode & 0o022:", "or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX):", "test_walk[sticky-input]"),
    ("private final parent", "if st.st_mode & 0o077:", "if False:", "test_walk[0750-output]"),
    ("nofollow directory", "os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC", "os.O_DIRECTORY | os.O_CLOEXEC", "test_walk[symlink-input]"),
    ("nofollow credential", "os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK", "os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK", "test_files[symlink]"),
    ("credential permissions", "or st.st_mode & 0o077 or not 0 <", "or not 0 <", "test_files[group]"),
    ("credential owner", "or st.st_uid not in (0, os.geteuid())\n", "\n", "test_files[foreign]"),
    ("ambient credential", "if \"MESH_GATEWAY_TOKEN\" in os.environ:", "if False:", "test_no_alternate_credential"),
    ("sync directory", "os.fsync(parent)", "pass", "test_delivery"),
    ("sync file", "os.fsync(fd)", "pass", "test_delivery"),
)

def main():
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="rotate-tests-") as tmp:
        tree = Path(tmp) / "tree"
        shutil.copytree(root, tree, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "*.egg-info", ".venv", "venv"))
        for label, old, new, node in CASES:
            source = tree / ("src/swarph_cli/_credential_args.py" if label == "default argparse error" else TARGET)
            original = source.read_text()
            if original.count(old) != 1:
                raise SystemExit("stale control: " + label)
            source.write_text(original.replace(old, new))
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            # A subprocess must import the disposable checkout, not an editable install.
            env["PYTHONPATH"] = os.pathsep.join([str(tree / "src"),str(tree),env.get("PYTHONPATH","")])
            result = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=no",
                                     "--disable-warnings", "tests/test_1970_peer_rotate.py::" + node],
                                    cwd=tree, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, timeout=100)
            if result.returncode != 1 or " failed" not in result.stdout:
                raise SystemExit(f"{label}: not killed by its assertion (rc={result.returncode})")
            source.write_text(original)
            print("killed:", label, flush=True)
    print(f"{len(CASES)}/{len(CASES)} killed")


if __name__ == "__main__":
    main()
