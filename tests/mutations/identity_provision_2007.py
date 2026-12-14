"""Card #2007: run fixture-only single mutations of identity_provision in a disposable copy."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

TARGET = "src/swarph_cli/commands/identity_provision.py"
TESTS = "tests/test_2007_identity_provision.py::"
CASES = (
    ("drop the euid-0 refusal", "if os.geteuid() == 0:", "if False:", "test_refuses_euid0"),
    ("drop os_user==cell", 'if a.provider == "codex" and a.os_user != cell:', "if False:",
     "test_codex_os_user_must_equal_cell"),
    ("skip the manifest sha check", 'elif j.get("manifest_sha256") != sha:', "elif False:",
     "test_manifest_change_refuses_resume"),
    ("lock without O_EXCL", "os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)", "os.O_WRONLY | os.O_CREAT, 0o600)",
     "test_lock_exclusive_and_stale_lock_holds"),
    ("allow out-of-order phases", "break  # strict order: no later phase runs while an earlier one is unfinished",
     "continue", "test_strict_phase_order"),
    ("skip the result-file owner check", "or st.st_uid != TRUSTED_UID or st.st_mode & 0o022 or st.st_size > limit",
     "or st.st_mode & 0o022 or st.st_size > limit", "test_result_file_trust[foreign-owner]"),
    ("open the result file without O_NOFOLLOW", "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)",
     "os.O_RDONLY | os.O_NONBLOCK, dir_fd=fd)", "test_result_file_trust[symlink]"),
    ("accept N'<=N at P5", "if not after_gen > before_gen:", "if False:", "test_p5_result[new<=N->hold]"),
    ("accept P5 without old: refused", 'if rotated_old != "refused":', "if False:",
     "test_p5_result[old-answers->fail]"),
    ("skip the canary's credential_author check", 'if row.get("credential_author") != c:', "if False:",
     "test_canary[claimed-author]"),
    ("skip the canary's created_at>rotate check",
     'fresh = _when(row.get("created_at")) > _when(_phase(j, "P5")["at"])', "fresh = True",
     "test_canary[before-rotate]"),
    ("reach P9 without P8 PASS", ' and _phase(j, "P8")["state"] == "passed"', "",
     "test_retire_gated_and_neighbours_untouched"),
    ("write a journal on --dry-run", "return _print_plan(m)", "_print_plan(m)", "test_dry_run_writes_nothing[codex]"),
    ("accept MESH_GATEWAY_TOKEN", 'if "MESH_GATEWAY_TOKEN" in os.environ:', "if False:", "test_no_secret_anywhere"),
    ("print the value in a config refusal", "', '.join(label for label, _ in bad)",
     "', '.join(f'{label}={got}' for label, got in bad)", "test_codex_config_create_verify_refuse"),
    ("P5 satisfied on an absent old path without (b2)", "proof = _b2_proof(m, gen)", 'proof = "clean"',
     "test_p5_satisfied_needs_cell_whoami_and_proof[old-absent-no-b2->hold]"),
)


def main():
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="identity-tests-") as tmp:
        tree = Path(tmp) / "tree"
        shutil.copytree(root, tree, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "*.egg-info", ".venv", "venv"))
        source = tree / TARGET
        original = source.read_text()
        for label, old, new, node in CASES:
            if original.count(old) != 1:
                raise SystemExit("stale control: " + label)
            source.write_text(original.replace(old, new))
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            # A subprocess must import the disposable checkout, not an editable install.
            env["PYTHONPATH"] = os.pathsep.join([str(tree / "src"), str(tree), env.get("PYTHONPATH", "")])
            result = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider",
                                     "--disable-warnings", TESTS + node],
                                    cwd=tree, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, timeout=100)
            if result.returncode != 1 or " failed" not in result.stdout:
                raise SystemExit(f"{label}: not killed by its assertion (rc={result.returncode})")
            source.write_text(original)
            print("killed:", label, flush=True)
    print(f"{len(CASES)}/{len(CASES)} killed")


if __name__ == "__main__":
    main()
