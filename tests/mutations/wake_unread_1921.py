"""Isolated, offline mutation checks for card #1921 (wake_watchdog unread-age
leg and the allowlisted restart). One exact replacement per mutant in a scratch
copy; the named test must fail on an assertion. Run: python3 tests/mutations/wake_unread_1921.py"""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
TARGET = "src/swarph_cli/scripts/wake_watchdog.py"
SUITE = "tests/test_1921_unread_wake.py"
CASES = [
    ("stuck at exactly 3h", "if now - since > stuck:", "if now - since >= stuck:", "three_hours_exactly"),
    ("rise counts as progress", "if prev is None or prev <= 0 or n < prev or since is None:",
     "if prev is None or prev <= 0 or n != prev or since is None:", "unread_scan_shapes"),
    ("decrease not progress", "if prev is None or prev <= 0 or n < prev or since is None:",
     "if prev is None or prev <= 0 or since is None:", "unread_scan_shapes"),
    ("None resets the run", "        if n is None or isinstance(n, bool) or not isinstance(n, int):\n            continue",
     "        if n is None or isinstance(n, bool) or not isinstance(n, int):\n            _clear_unread(_unread_rec(state, name))\n            continue", "three_hours_exactly"),
    ("monitor alive suppresses the leg", "    _unread_leg(cells, state, state_path, now,",
     "    _unread_leg({n: i for n, i in cells.items() if not _watching(i, snapshot, cell=n, proc_root=proc_root)}, state, state_path, now,",
     "no_allowlisted_unit_alerts"),
    ("restart every stuck pass", "        if units and restarted_at is None:", "        if units:", "restarts_once_then_alerts"),
    ("no grace after restart", "        if restarted_at is not None and now - restarted_at < UNREAD_RESTART_GRACE_SECONDS:",
     "        if False:", "restarts_once_then_alerts"),
    ("no realert hold", "    if u.get(\"outage\") and alerted_at is not None and now - alerted_at < REALERT_SECONDS:",
     "    if False:", "restarts_once_then_alerts"),
    ("restart in system scope", '["systemctl", "--user", "restart", unit]', '["systemctl", "restart", unit]',
     "only_systemctl_user_restart"),
    ("dry run restarts", '            if dry_run:\n                return "would-restart"', '            pass',
     "dry_run_prints_the_restart"),
    ("unit need not name its cell", "                    or not _names_cell(unit, cell)):", "                    ):",
     "allowlist_refuses_units"),
    ("cell name unbounded", "    return unit.rsplit(\".\", 1)[0] in {prefix + cell for prefix in WAKE_UNIT_PREFIXES}",
     "    return cell in unit", "known_prefix_plus_the_exact or another_cells_unit"),
    ("cell name unbounded on the right", "    return unit.rsplit(\".\", 1)[0] in {prefix + cell for prefix in WAKE_UNIT_PREFIXES}",
     "    return unit.startswith(tuple(prefix + cell for prefix in WAKE_UNIT_PREFIXES))", "known_prefix_plus_the_exact"),
    ("any prefix accepted", "    return unit.rsplit(\".\", 1)[0] in {prefix + cell for prefix in WAKE_UNIT_PREFIXES}",
     "    return re.search(rf\"(?:^|[@-]){re.escape(cell)}$\", unit.rsplit(\".\", 1)[0]) is not None",
     "known_prefix_plus_the_exact"),
    ("a known prefix dropped", '"swarph-codex-waker@", "swarph-codex-outbox@")', '"swarph-codex-waker@")',
     "known_prefix_plus_the_exact"),
    ("legacy peer name skips the pass", "_PEER_NAME.fullmatch(name) or _LEGACY_PEER_NAME.fullmatch(name)",
     "_PEER_NAME.fullmatch(name)", "legacy_peer_name_does_not_skip"),
    ("any peer name accepted", "_PEER_NAME.fullmatch(name) or _LEGACY_PEER_NAME.fullmatch(name)",
     "name", "malformed_name_beside"),
    ("legacy name matched at its start only", "_LEGACY_PEER_NAME.fullmatch(name)", "_LEGACY_PEER_NAME.match(name)",
     "malformed_name_beside"),
    ("listed cell without a directory not counted", "{**dict.fromkeys(allowlist, \"\"), **cells}", "{**cells}",
     "without_a_state_directory"),
    ("cell with an empty unit list not listed", "        allowed[cell] = []\n        for unit in units:",
     "        if units:\n            allowed[cell] = []\n        for unit in units:", "without_a_state_directory"),
    ("listed cell need not be an enabled peer",
     "    cells = drop_retired(retain_registered(\n        {**dict.fromkeys(allowlist, \"\"), **cells}, state, names))",
     "    cells = drop_retired({**dict.fromkeys(allowlist, \"\"), **cells})", "retired_or_not_an_enabled_peer"),
    ("listed retired cell counted",
     "    cells = drop_retired(retain_registered(\n        {**dict.fromkeys(allowlist, \"\"), **cells}, state, names))",
     "    cells = retain_registered(\n        {**dict.fromkeys(allowlist, \"\"), **cells}, state, names)",
     "retired_or_not_an_enabled_peer"),
    ("duplicate units kept", "            if unit not in allowed[cell]:\n                allowed[cell].append(unit)",
     "            allowed[cell].append(unit)", "duplicated_unit_line"),
    ("wildcard units allowed", '_UNIT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._:-]*\\.(service|timer)")',
     '_UNIT_NAME = re.compile(r"[A-Za-z0-9*?\\[\\]][A-Za-z0-9@._:*?\\[\\]-]*\\.(service|timer)")', "pattern_cell_key"),
    ("loose allowlist file trusted", "    if st.st_mode & 0o022:", "    if False:", "group_or_other_writable"),
    ("retired lanes kept", "    cells = drop_retired(cells)\n", "", "retired_lanes_raise_no_alert"),
    ("cursor not retired", 'RETIRED_LANES = ("copilot", "cursor-*", "grok-*")', 'RETIRED_LANES = ("copilot", "grok-*")',
     "retired_lanes_raise_no_alert"),
    ("count read as the sender", "    token = _read_service_token() or _bearer(token_file, sender) or None",
     "    token = _bearer(token_file, sender) or None", "read_as_the_watchdog_identity"),
    ("drain does not clear the outage", "        if n <= 0:\n            _clear_unread(u)\n            continue",
     "        if n <= 0:\n            continue", "drain_to_zero_clears"),
    ("silent self alert counts as sent", "        if not channels:", "        if False:", "own_identity_without"),
]


def main():
    if os.name != "posix":
        raise SystemExit("Run in a disposable POSIX test environment.")
    failed = []
    for label, old, new, test in CASES:
        with tempfile.TemporaryDirectory(prefix="wake-unread-mutants-") as folder:
            work = Path(folder)
            shutil.copytree(ROOT / "src", work / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
            (work / "tests").mkdir()
            for name in ("conftest.py", "test_1921_unread_wake.py"):
                shutil.copy2(ROOT / "tests" / name, work / "tests" / name)
            (work / "deploy").mkdir()
            shutil.copy2(ROOT / "deploy" / "wake-restart-allowlist.example.json", work / "deploy")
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
