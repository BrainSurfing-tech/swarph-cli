"""Assisted memory saver loop (Stage 2) + Restore helper."""

import argparse
import datetime
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from swarph_cli.cell import Cell, load_cell, CellError
from swarph_cli.checkpoints import (
    _read_text_nofollow,
    atomic_write_checkpoint_file,
    get_checkpoints_config,
    has_any_checkpoint_file,
    is_checkpoint_rel_path,
    list_checkpoint_archives,
    reconcile_checkpoints_with_repo,
    repo_checkpoints_contained_in_archives,
    repo_checkpoints_contained_locally,
    rotate_checkpoints,
    seed_from_session_log,
)
from swarph_cli.commands.spawn import MEMBRANES
from swarph_cli.redact import redact_text_forced
import swarph_cli.proc_limit as proc_limit


def get_memory_repo_path(cell: Cell) -> Path:
    # Memory repos are stored locally under ~/.local/share/swarph/memory/<role>
    return Path.home() / ".local" / "share" / "swarph" / "memory" / cell.role


def _get_files_to_sync(cell: Cell) -> list[tuple[str, Path]]:
    files_to_sync = []
    # Common (provider-agnostic)
    if (cell.cwd / "CURRENT_TASK.md").exists():
        files_to_sync.append(("CURRENT_TASK.md", cell.cwd / "CURRENT_TASK.md"))
    # Provider-specific memory lives in the membrane (non-discriminatory dispatch)
    membrane = MEMBRANES.get(cell.provider)
    if membrane is not None:
        files_to_sync += membrane.memory_sync_files(cell)
    if get_checkpoints_config(cell).enabled:
        try:
            cp_live = cell.cwd / "checkpoints.md"
            if cp_live.is_file() and not cp_live.is_symlink():
                files_to_sync.append(("checkpoints.md", cp_live))
            for archive_path in list_checkpoint_archives(cell.cwd):
                files_to_sync.append((archive_path.name, archive_path))
        except OSError as exc:
            print(f"swarph memory-sync: checkpoints skipped: {exc}", file=sys.stderr)
    return files_to_sync


def _clone_if_missing(repo_url: str, repo_dir: Path) -> bool:
    if not (repo_dir / ".git").is_dir():
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        if "://" not in repo_url and "@" not in repo_url:
            repo_url = f"git@github.com:{repo_url}.git"
        try:
            # lasting: a first clone has no bound; a later pull is bounded
            subprocess.run(["git", "clone", repo_url, str(repo_dir)], check=True)
        except subprocess.CalledProcessError as exc:
            print(f"swarph: git clone failed: {exc}", file=sys.stderr)
            return False
    return True


def perform_restore(cell: Cell) -> Optional[str]:
    """Stage 3: Restore files from memory repo to the filesystem.
    
    Returns the text of CURRENT_TASK.md if it exists and was restored,
    so the caller can surface it to the context window.
    """
    am = cell.assisted_memory
    if not am or not am.get("enabled"):
        return None

    repo_url = am["repo"]
    repo_dir = get_memory_repo_path(cell)

    if not _clone_if_missing(repo_url, repo_dir):
        return None

    # pull --ff-only
    try:
        proc_limit.call(subprocess.run, ["git", "-C", str(repo_dir), "pull", "--ff-only", "origin", "main"], check=True, capture_output=True, timeout=proc_limit.GIT_NETWORK_S, role="command", site="memory_sync.86")
    except subprocess.TimeoutExpired as exc:
        # Spawn catches this and goes on. Say the limit here; main() never sees it.
        print(proc_limit.command_sentence(exc.cmd, exc.timeout), file=sys.stderr)
        return None
    except subprocess.CalledProcessError as exc:
        print(f"swarph: memory pull --ff-only failed (diverged/offline?): {exc}", file=sys.stderr)
        return None

    cfg = get_checkpoints_config(cell)
    restore_checkpoints = cfg.enabled
    cwd_had_checkpoints_state = False
    if cfg.enabled:
        try:
            cwd_had_checkpoints_state = has_any_checkpoint_file(cell.cwd)
        except OSError as exc:
            print(f"swarph spawn: checkpoints restore skipped: {exc}", file=sys.stderr)
            restore_checkpoints = False
    checkpoint_live_src: Optional[Path] = None
    checkpoint_archives_src: list[tuple[str, Path]] = []

    # Walk the repo dir and copy everything back, EXCEPT .git and .gitignore
    for root, dirs, files in os.walk(repo_dir):
        if ".git" in dirs:
            dirs.remove(".git")
        for f in files:
            if f == ".gitignore":
                continue
            
            src = Path(root) / f
            if f in ("CLAUDE.md", "AGENTS.md", "GEMINI.md") and src.stat().st_size == 0:
                print(f"swarph: SAFETY: remote {f} is empty. Refusing to restore and clobber local.", file=sys.stderr)
                continue

            rel = src.relative_to(repo_dir)
            if cfg.enabled and is_checkpoint_rel_path(rel.parts):
                if rel.parts[0] == "checkpoints.md":
                    checkpoint_live_src = src
                else:
                    checkpoint_archives_src.append((rel.parts[0], src))
                continue

            dest = None
            if rel.parts[0] in ("CURRENT_TASK.md", "CLAUDE.md", "AGENTS.md", "GEMINI.md", "inbox-cursor.json"):
                dest = cell.cwd / rel
            else:
                membrane = MEMBRANES.get(cell.provider)
                if membrane is not None:
                    dest = membrane.memory_restore_dest(rel.parts, cell)

            if dest:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(src.read_bytes())

    if cfg.enabled and restore_checkpoints:
        # Restore live checkpoints.md FIRST before any archive (crash-resilient order).
        live_ok = True
        if not cwd_had_checkpoints_state and checkpoint_live_src is not None:
            dest_live = cell.cwd / "checkpoints.md"
            try:
                atomic_write_checkpoint_file(dest_live, _read_text_nofollow(checkpoint_live_src))
            except OSError as exc:
                live_ok = False
                print(f"swarph spawn: checkpoints live restore skipped: {exc}", file=sys.stderr)
        if live_ok:
            for archive_name, archive_src in sorted(checkpoint_archives_src, key=lambda item: item[0]):
                dest_archive = cell.cwd / archive_name
                try:
                    if dest_archive.is_symlink():
                        raise OSError(f"Refusing symlink archive path: {dest_archive}")
                    if not dest_archive.exists():
                        atomic_write_checkpoint_file(dest_archive, _read_text_nofollow(archive_src))
                except OSError as exc:
                    print(f"swarph spawn: checkpoint archive restore skipped ({archive_name}): {exc}", file=sys.stderr)
                    continue

    current_task = cell.cwd / "CURRENT_TASK.md"
    if current_task.exists():
        return current_task.read_text(encoding="utf-8")
    return None


def _run_checkpoint_maintenance(cell: Cell) -> None:
    """Run local checkpoint seed and rotation, isolating OSErrors to stderr."""
    try:
        seed_from_session_log(cell)
    except OSError as exc:
        print(f"swarph memory-sync: checkpoints seed skipped: {exc}", file=sys.stderr)
    try:
        rotate_checkpoints(cell)
    except OSError as exc:
        print(f"swarph memory-sync: checkpoints rotation skipped: {exc}", file=sys.stderr)


def _commits_ahead(repo_dir: Path) -> Optional[int]:
    """Commits on HEAD that origin does not have.

    None means the count was not read. That is not zero. The caller still
    tries the push. A limit leaves this function still raised.
    """
    proc = proc_limit.call(
        subprocess.run,
        ["git", "-C", str(repo_dir), "rev-list", "--count",
         "HEAD", "--not", "--remotes=origin"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=proc_limit.GIT_LOCAL_S, role="command", site="memory_sync.ahead",
    )
    if proc.returncode != 0:
        return None
    try:
        return int((proc.stdout or "0").strip() or "0")
    except ValueError:
        return None


def _push_main(repo_dir: Path) -> None:
    """Push, or name an open push and let main() return the limit code."""
    try:
        proc_limit.call(
            subprocess.run,
            ["git", "-C", str(repo_dir), "push", "origin", "main"],
            check=True, capture_output=True,
            timeout=proc_limit.GIT_NETWORK_S, role="command", site="memory_sync.push",
        )
    except subprocess.TimeoutExpired:
        print("swarph memory-sync: push is still open", file=sys.stderr)
        raise
    except subprocess.CalledProcessError as exc:
        print(f"swarph memory-sync: push is still open: {exc}", file=sys.stderr)
        raise


def run_memory_sync(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="swarph memory-sync")
    parser.add_argument("cell_yaml", help="Path to cell.yaml")
    args = parser.parse_args(argv)

    try:
        cell = load_cell(Path(args.cell_yaml))
    except CellError as exc:
        print(f"swarph memory-sync: {exc}", file=sys.stderr)
        return 1

    cfg = get_checkpoints_config(cell)
    am = cell.assisted_memory
    if not am or not am.get("enabled"):
        if cfg.enabled:
            _run_checkpoint_maintenance(cell)
        print("swarph memory-sync: assisted_memory not enabled for this cell. Exiting.", file=sys.stderr)
        return 0

    repo_url = am["repo"]
    repo_dir = get_memory_repo_path(cell)

    if not _clone_if_missing(repo_url, repo_dir):
        return 1

    gitignore_path = repo_dir / ".gitignore"
    if not gitignore_path.exists():
        gitignore_path.write_text("secrets/\n.*creds*\n*.token\n", encoding="utf-8")
        proc_limit.call(subprocess.run, ["git", "-C", str(repo_dir), "add", ".gitignore"], check=True, timeout=proc_limit.GIT_LOCAL_S, role="command", site="memory_sync.204")

    try:
        proc_limit.call(subprocess.run, ["git", "-C", str(repo_dir), "pull", "--ff-only", "origin", "main"], check=True, capture_output=True, timeout=proc_limit.GIT_NETWORK_S, role="command", site="memory_sync.207")
    except subprocess.TimeoutExpired:
        raise
    except subprocess.CalledProcessError:
        pass

    # EMPTY-GUARD check
    membrane = MEMBRANES.get(cell.provider)
    guard_file = membrane.memory_guard_file(cell) if membrane is not None else None

    if guard_file and (not guard_file.exists() or guard_file.stat().st_size == 0):
        print(f"[auto_sync] {datetime.datetime.now(datetime.timezone.utc).strftime('%FT%TZ')} SAFETY: {guard_file} missing or empty — skipping sync", file=sys.stderr)
        return 0

    if cfg.enabled:
        try:
            reconcile_checkpoints_with_repo(cell, repo_dir)
        except OSError as exc:
            print(f"swarph memory-sync: checkpoints reconciliation skipped: {exc}", file=sys.stderr)
        _run_checkpoint_maintenance(cell)
        try:
            reconcile_checkpoints_with_repo(cell, repo_dir)
        except OSError as exc:
            print(f"swarph memory-sync: checkpoints reconciliation skipped: {exc}", file=sys.stderr)

    files_to_sync = _get_files_to_sync(cell)
    for rel_path, abs_path in files_to_sync:
        is_cp = cfg.enabled and is_checkpoint_rel_path((rel_path,))
        if cfg.enabled and rel_path == "checkpoints.md":
            try:
                if not repo_checkpoints_contained_locally(cell.cwd, repo_dir):
                    print(
                        "swarph memory-sync: refusing to stage checkpoints.md over unseen repo copy",
                        file=sys.stderr,
                    )
                    continue
            except OSError as exc:
                print(f"swarph memory-sync: checkpoints sync check skipped ({abs_path}): {exc}", file=sys.stderr)
                continue
        dest = repo_dir / rel_path
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if is_cp and abs_path.is_symlink():
                raise OSError(f"Refusing symlink checkpoint file: {abs_path}")
            raw_bytes = abs_path.read_bytes()
        except OSError as exc:
            if is_cp:
                print(f"swarph memory-sync: checkpoints file skipped ({abs_path}): {exc}", file=sys.stderr)
                continue
            print(f"swarph memory-sync: refusing to sync unreadable file {abs_path}: {exc}", file=sys.stderr)
            return 1
        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            print(
                f"swarph memory-sync: warning: {abs_path} contains non-UTF-8 bytes; decoding with replacement before redaction",
                file=sys.stderr,
            )
            content = raw_bytes.decode("utf-8", errors="replace")
        redacted = redact_text_forced(content, caller="memory-sync") or ""
        try:
            # The input was decoded from bytes; its line endings are already
            # present. A second Windows newline translation makes CRLF CRCRLF.
            dest.write_text(redacted, encoding="utf-8", newline="")
            proc_limit.call(subprocess.run, ["git", "-C", str(repo_dir), "add", str(dest)], check=True, timeout=proc_limit.GIT_LOCAL_S, role="command", site="memory_sync.269")
        except OSError as exc:
            if is_cp:
                print(f"swarph memory-sync: checkpoints sync skipped ({abs_path}): {exc}", file=sys.stderr)
                continue
            raise

    if cfg.enabled:
        try:
            cp_live = cell.cwd / "checkpoints.md"
            if (
                not cp_live.exists()
                and not cp_live.is_symlink()
                and list_checkpoint_archives(cell.cwd)  # defence in depth: only git-rm after local rotation
                and repo_checkpoints_contained_in_archives(cell.cwd, repo_dir)
            ):
                proc_limit.call(subprocess.run, 
                    ["git", "-C", str(repo_dir), "rm", "-f", "--ignore-unmatch", "checkpoints.md"],
                    check=True,
                    capture_output=True,
                 timeout=proc_limit.GIT_LOCAL_S, role="command", site="memory_sync.285")
        except OSError as exc:
            print(f"swarph memory-sync: checkpoints git-rm check skipped: {exc}", file=sys.stderr)

    diff_check = proc_limit.call(subprocess.run, ["git", "-C", str(repo_dir), "diff", "--cached", "--quiet"], timeout=proc_limit.GIT_LOCAL_S, role="command", site="memory_sync.293")
    if diff_check.returncode != 0:
        ts = datetime.datetime.now(datetime.timezone.utc).strftime('%FT%TZ')
        try:
            proc_limit.call(subprocess.run, ["git", "-C", str(repo_dir), "commit", "-m", f"auto-snapshot {ts}"], check=True, capture_output=True, timeout=proc_limit.GIT_LOCAL_S, role="command", site="memory_sync.296")
        except subprocess.TimeoutExpired:
            raise
        try:
            _push_main(repo_dir)
        except subprocess.CalledProcessError:
            return 1
    else:
        ahead = _commits_ahead(repo_dir)
        if ahead is None or ahead:
            if ahead is None:
                print("swarph memory-sync: the unpushed count is unknown", file=sys.stderr)
            else:
                print("swarph memory-sync: commits are not pushed", file=sys.stderr)
            try:
                _push_main(repo_dir)
            except subprocess.CalledProcessError:
                return 1

    return 0
