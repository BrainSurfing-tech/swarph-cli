"""Ordinary CLI argument/payload controls for card #1925, with fake transport."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
SOURCE = "src/swarph_cli/commands/board.py"
TEST = "tests/test_board_obligation_close.py::"
BAD = TEST + "test_invalid_replacement_refused_before_any_io"
GOOD = TEST + "test_close_transmits_typed_replacement"
CASES = (
    ("validation call omitted", "            _validate_close_replacement(args)", "            pass",
     BAD + "[missing-replacement]"),
    ("zero supersedes accepted", "args.supersedes <= 0", "args.supersedes < 0",
     BAD + "[zero-supersedes]"),
    ("zero replacement row accepted", "args.replacement_row <= 0", "args.replacement_row < 0",
     BAD + "[zero-row]"),
    ("nonhex head accepted", 're.fullmatch(r"[0-9a-fA-F]{40}", args.replacement_head)',
     're.fullmatch(r".{40}", args.replacement_head)', BAD + "[nonhex-head]"),
    ("head length not exact", 're.fullmatch(r"[0-9a-fA-F]{40}", args.replacement_head)',
     're.fullmatch(r"[0-9a-fA-F]+", args.replacement_head)', BAD + "[short-head]"),
    ("missing replacement accepted", "if has_row == has_head:", "if False:",
     BAD + "[missing-replacement]"),
    ("replacement flag accepted on ordinary outcome", "elif has_row or has_head:", "elif False:",
     BAD + "[pass-replacement-row]"),
    ("supersedes accepted without PASS", 'if args.supersedes is not None and args.outcome != "pass":',
     "if False:", BAD + "[fail-supersedes]"),
    ("typed replacement dropped", "if value is not None:\n                        payload[key] = value",
     "if False:\n                        payload[key] = value", GOOD + "[superseded-row]"),
    ("mixed-case head changed", "payload[key] = value",
     'payload[key] = value.lower() if key == "replacement_head" else value', GOOD + "[superseded-head-mixed]"),
    ("ordinary outcome refused", "elif has_row or has_head:", "elif True:",
     TEST + "test_plain_close_outcomes_and_existing_fields_are_unchanged[pass]"),
)


def run(case):
    label, old, new, node = case
    with tempfile.TemporaryDirectory(prefix="close-shape-mutant-", dir=ROOT) as folder:
        work = Path(folder)
        shutil.copytree(ROOT / "src", work / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        (work / "tests").mkdir()
        shutil.copyfile(ROOT / "tests/test_board_obligation_close.py",
                        work / "tests/test_board_obligation_close.py")
        shutil.copyfile(ROOT / "pyproject.toml", work / "pyproject.toml")
        target = work / SOURCE
        body = target.read_text(encoding="utf-8")
        assert body.count(old) == 1, label
        target.write_text(body.replace(old, new), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "--noconftest", "-p", "no:cacheprovider",
             "-q", "--tb=short", "--basetemp=pytest-tmp", node], cwd=work,
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 1 or "1 failed" not in result.stdout or "ERROR collecting" in result.stdout:
            raise RuntimeError(f"{label}: expected one failed assertion, rc={result.returncode}\n{result.stdout}")
        return f"{label}: killed by {node}"


def main():
    with ThreadPoolExecutor(max_workers=3) as pool:
        for line in pool.map(run, CASES):
            print(line, flush=True)
    print(f"{len(CASES)}/{len(CASES)} controls killed", flush=True)


if __name__ == "__main__":
    main()
