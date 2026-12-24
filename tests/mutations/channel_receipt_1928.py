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
    ("batch left queued during its POST", '        self.cursor["receipt_inflight"] = list(batch)\n        self._save()\n',
     '        self.cursor["receipt_inflight"] = list(batch)\n', "leaves_the_durable_queue"),
    ("receipt sends nothing", "            confirmed, answered = set(confirmed), set(answered) | set(confirmed)",
     "            confirmed, answered = set(), set(answered)", "question_pushed_ok or end_to_end_marks"),
    ("skipped ids counted as marked", "        marked_ids = [i for i in batch if i in confirmed]",
     "        marked_ids = list(batch) if confirmed else []", "end_to_end_marks"),
    ("log names the ids", '                  f"(left unread){tail}", file=sys.stderr, flush=True)',
     '                  f"(left unread){tail} ids={batch}", file=sys.stderr, flush=True)',
     "failed_receipt_is_not_retried"),
    ("receipts on without a gateway", "    if not gateway:\n        print(", "    if False:\n        print(",
     "receipts_off_when_the_gateway"),
    ("self-receipt left in pending (counts as confirmed)", '            self.cursor["pending_read_ids"] = [i for i in pending if i not in batch]\n',
     "            pass\n", "never_clears_an_unverifiable"),
    ("self-receipts not counted", '        self._count_self_receipted([i for i in marked_ids + unanswered\n',
     '        self._count_self_receipted([i for i in unanswered\n', "never_flips_the_heartbeat"),
    ("self-receipted status reads confirmed", '            return "unconfirmed", f"{selfed} pushed, self-receipted, not session-confirmed"',
     '            return "confirmed", None', "never_flips_the_heartbeat"),
    ("any external read clears self-receipts", "            if type(top) is int and any(msg_id > top for msg_id in acked):",
     "            if type(top) is int and acked:", "older_than_the_self_receipts"),
    ("external read never clears self-receipts", "            if type(top) is int and any(msg_id > top for msg_id in acked):",
     "            if False:", "later_question_still_confirms"),
    ("unmarked id not restored to watch", '            self.cursor["pending_read_ids"] = sorted(set(self.cursor["pending_read_ids"]) | {\n                i for i in unmarked if i in pending})',
     '            pass', "did_not_confirm_stays_under_watch"),
    ("inflight dropped on recovery", "        self.cursor.pop(\"receipt_inflight\")\n        self._count_self_receipted(ids)",
     "        self.cursor.pop(\"receipt_inflight\")", "crash_during_the_post"),
    ("heartbeat lacks the separate count", '            payload["self_receipted"] = selfed', "            pass", "never_flips_the_heartbeat"),
    ("gateway status ignored", "            if 200 <= status < 300:\n",
     "            if isinstance(body, dict) and \"ids\" in body:\n", "gateway_down"),
    ("no answer goes back under watch", "        unmarked = [i for i in batch if i in answered and i not in confirmed]",
     "        unmarked = [i for i in batch if i not in confirmed]", "no_answer_is_self_receipted"),
    ("no answer not counted", "        unanswered = [i for i in batch if i not in answered]",
     "        unanswered = []", "no_answer_is_self_receipted or raises_counts_self_receipted"),
    ("a raised receipt treated as answered", "            confirmed, answered = set(), set()\n",
     "            confirmed, answered = set(), set(batch)\n", "raises_counts_self_receipted"),
    ("transport error (status 0) treated as an answer", "            elif 400 <= status < 500:",
     "            else:", "transport_error_is_no_answer"),
    ("4xx not an answer", "            elif 400 <= status < 500:",
     "            elif False:", "4xx_goes_back_under_watch"),
    ("5xx treated as an answer", "            elif 400 <= status < 500:",
     "            elif status >= 400:", "5xx_after_the_commit"),
    ("dropped connection treated as an answer", "            except Exception:  # socket timeout mid-read, reset: no answer\n                continue",
     "            except Exception:  # socket timeout mid-read, reset: no answer\n                answered.update(chunk)\n                continue",
     "dropped_answer_never_confirms"),
    ("batch retried on a later poll", '        if "receipt_pending" not in self.cursor:\n            return 0, 0\n        self.cursor.pop("receipt_pending")\n',
     '        if "receipt_pending" not in self.cursor:\n            return 0, 0\n', "gateway_down or leaves_the_durable_queue"),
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
