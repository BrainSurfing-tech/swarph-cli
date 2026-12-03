"""Isolated, offline mutation checks for card #1928 (channel-serve read
receipts). One exact replacement per mutant in a scratch copy; the named test
must fail on an assertion. Run: python3 tests/mutations/channel_receipt_1928.py"""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
TARGET = "src/swarph_cli/channel.py"
SUITE = "tests/test_1928_channel_read_receipt.py"
CASES = [
    ("marked before the write", "        try:\n            _write(note)\n        except (OSError, ValueError):\n            failed += 1\n            continue\n        msg_id = _frame_id(note)\n        if msg_id is not None:\n            chan.delivered(msg_id)\n",
     "        msg_id = _frame_id(note)\n        if msg_id is not None:\n            chan.delivered(msg_id)\n        try:\n            _write(note)\n        except (OSError, ValueError):\n            failed += 1\n            continue\n",
     "push_error_leaves"),
    ("failed write still marked", "            failed += 1\n            continue\n        msg_id = _frame_id(note)",
     "            failed += 1\n        msg_id = _frame_id(note)", "push_error_leaves or end_to_end"),
    ("every kind marked", '    if str(meta.get("kind") or "").strip().lower() not in RECEIPT_KINDS:\n        return None\n', "",
     "only_informational_kinds or question_pushed_ok"),
    ("question marked", 'RECEIPT_KINDS = frozenset({"fyi", "status", "answer"})',
     'RECEIPT_KINDS = frozenset({"fyi", "status", "answer", "question"})', "question_pushed_ok"),
    ("kind case-sensitive", '    if str(meta.get("kind") or "").strip().lower() not in RECEIPT_KINDS:',
     '    if str(meta.get("kind") or "") not in RECEIPT_KINDS:', "only_informational_kinds"),
    ("queue not durable", "        if msg_id not in queue:\n            queue.append(msg_id)\n            self._save()",
     "        if msg_id not in queue:\n            queue.append(msg_id)", "restart_between_push_and_receipt"),
    ("batch left queued during its POST", '        self.cursor.pop("receipt_pending")\n        self._save()\n        if not batch:',
     '        if not batch:', "leaves_the_durable_queue"),
    ("receipt sends nothing", "            confirmed = set(self.receipt(batch) or ())",
     "            confirmed = set()", "question_pushed_ok or end_to_end_marks"),
    ("skipped ids counted as marked", "        marked = sum(1 for i in batch if i in confirmed)",
     "        marked = len(batch) if confirmed else 0", "end_to_end_marks"),
    ("log names the ids", '            print(f"swarph channel receipts: {marked} marked read, {failed} not marked (left unread)",',
     '            print(f"swarph channel receipts: {marked} marked read, {failed} not marked (left unread) ids={batch}",',
     "failed_receipt_is_not_retried"),
    ("receipts on without a gateway", "    if not gateway:\n        print(", "    if False:\n        print(",
     "receipts_off_when_the_gateway"),
    ("gateway status ignored", "            if 200 <= status < 300 and isinstance(body, dict) and isinstance(body.get(\"ids\"), list):",
     "            if isinstance(body, dict) and isinstance(body.get(\"ids\"), list):", "gateway_down"),
    ("batch retried on a later poll", '        if "receipt_pending" not in self.cursor:\n            return 0, 0\n        self.cursor.pop("receipt_pending")\n        self._save()\n        if not batch:\n            return 0, 0',
     '        if not batch:\n            return 0, 0', "gateway_down or leaves_the_durable_queue"),
]


def main():
    if os.name != "posix":
        raise SystemExit("Run in a disposable POSIX test environment.")
    failed = []
    for label, old, new, test in CASES:
        with tempfile.TemporaryDirectory(prefix="channel-receipt-mutants-") as folder:
            work = Path(folder)
            shutil.copytree(ROOT / "src", work / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
            (work / "tests").mkdir()
            for name in ("conftest.py", "test_1928_channel_read_receipt.py"):
                shutil.copy2(ROOT / "tests" / name, work / "tests" / name)
            shutil.copy2(ROOT / "pyproject.toml", work)
            target = work / TARGET
            source = target.read_text(encoding="utf-8")
            if source.count(old) != 1:
                raise SystemExit(f"mutation anchor changed: {label}")
            target.write_text(source.replace(old, new), encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                     SUITE, "-k", test], cwd=work, capture_output=True, text=True, timeout=300,
                                    env={"PYTHONPATH": str(work / "src"), "PATH": "/usr/bin:/bin",
                                         "PYTHONDONTWRITEBYTECODE": "1"})
            killed = result.returncode == 1 and ("AssertionError" in result.stdout or "assert " in result.stdout)
            print(("KILLED: " if killed else "SURVIVED: ") + label, flush=True)
            if not killed:
                failed.append((label, result.stdout[-2000:]))
    print(f"{len(CASES) - len(failed)}/{len(CASES)} killed")
    for label, out in failed:
        print("----", label)
        print(out)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
