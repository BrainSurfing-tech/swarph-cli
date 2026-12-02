"""Isolated, offline mutation checks for card #1877's per-key accounting."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
RELATIVE = Path("src/swarph_cli/usage/xai.py")
TEST = "tests/test_1877_xai_usage.py::"
MUTATIONS = [
    ("missing key grouping", 'cutoff, ["api_key_id"]', 'cutoff, []',
     "test_read_xai_writes_only_the_documented_snapshot"),
    ("untrusted group label", "key_id = group[0]", 'key_id = series["groupLabels"][0]',
     "test_read_xai_writes_only_the_documented_snapshot"),
    ("non-ID retained", 'if (not isinstance(key_id, str) or not _TEAM.fullmatch(key_id)\n'
     '                or key_id.casefold() == key.casefold()):', "if not isinstance(key_id, str):",
     "test_grouping_failure_keeps_previous_snapshot[invalid_id]"),
    ("incomplete series accepted", 'data.get("limitReached", False) is not False or ', "",
     "test_grouping_failure_keeps_previous_snapshot[truncated]"),
    ("inconsistent sums accepted", "if (sum(v[0] for v in by_key.values()) > day_spend\n"
     "                or sum(v[1] for v in by_key.values()) > month_spend):", "if False:",
     "test_grouping_failure_keeps_previous_snapshot[over_count]"),
    ("duplicates accepted", "if key_id in by_key:", "if False:",
     "test_grouping_failure_keeps_previous_snapshot[duplicate]"),
    ("unmapped spend credited", "if key_id in mapping), Decimal(0)))", "), Decimal(0)))",
     "test_by_key_rendering_keeps_truth_and_counts_unmapped_spend"),
    ("untrusted owner emitted", "or cell not in cells or scrub_text(cell) != cell", "",
     "test_bad_mapping_is_not_echoed_and_cannot_fabricate_attribution"),
    ("unattributed source fabricated", 'if key_id is None or key_id == "":', "if False:",
     "test_unknown_group_and_missing_map_keep_truth_unattributed"),
    ("legacy appears attributed", "return None  # Legacy snapshot; do not substitute self-reports.",
     "return {}", "test_legacy_snapshot_does_not_substitute_caller_ledger"),
    ("top ten unrestricted", "[:_TOP_KEYS]", "", "test_display_top_ten_does_not_limit_accounting"),
    ("ascending key rank", "(-kv[1][index], kv[0])", "(kv[1][index], kv[0])",
     "test_display_top_ten_does_not_limit_accounting"),
]


def main():
    if os.name != "posix":
        raise SystemExit("Run in a disposable POSIX test environment.")
    with tempfile.TemporaryDirectory(prefix="xai-by-key-mutants-") as folder:
        scratch = Path(folder)
        shutil.copytree(ROOT / "src", scratch / "src", ignore=shutil.ignore_patterns("__pycache__"))
        (scratch / "tests").mkdir()
        for name in ("conftest.py", "test_1877_xai_usage.py"):
            shutil.copy2(ROOT / "tests" / name, scratch / "tests" / name)
        shutil.copy2(ROOT / "pyproject.toml", scratch)
        path = scratch / RELATIVE
        original = path.read_text(encoding="utf-8")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": str(scratch / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
        for name, old, new, test in MUTATIONS:
            if original.count(old) != 1:
                raise SystemExit(f"mutation anchor changed: {name}")
            path.write_text(original.replace(old, new, 1), encoding="utf-8")
            try:
                result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                         TEST + test], cwd=scratch, env=env, capture_output=True,
                                        text=True, timeout=60)
                if result.returncode != 1 or "1 failed" not in result.stdout:
                    raise SystemExit(f"mutation survived or test could not run: {name}\n{result.stdout}\n"
                                     f"{result.stderr}")
                print(f"{name}: killed by {test}", flush=True)
            finally:
                path.write_text(original, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
