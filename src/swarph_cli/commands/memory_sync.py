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
    has_checkpoints_synced_marker,
    is_checkpoint_rel_path,
    list_checkpoint_archives,
    merge_unsynced_checkpoints,
    rotate_checkpoints,
    seed_from_session_log,
    write_checkpoints_synced_marker,
)
from swarph_cli.commands.spawn import MEMBRANES
from swarph_cli.redact import redact_text_forced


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
        subprocess.run(["git", "-C", str(repo_dir), "pull", "--ff-only", "origin", "main"], check=True, capture_output=True)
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
        live_restored = False
        if not cwd_had_checkpoints_state and checkpoint_live_src is not None:
            dest_live = cell.cwd / "checkpoints.md"
            try:
                atomic_write_checkpoint_file(dest_live, _read_text_nofollow(checkpoint_live_src))
                live_restored = True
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
            if live_restored or checkpoint_live_src is None:
                try:
                    write_checkpoints_synced_marker(cell.cwd)
                except OSError as exc:
                    print(f"swarph spawn: checkpoints synced marker skipped: {exc}", file=sys.stderr)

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
        subprocess.run(["git", "-C", str(repo_dir), "add", ".gitignore"], check=True)

    try:
        subprocess.run(["git", "-C", str(repo_dir), "pull", "--ff-only", "origin", "main"], check=True, capture_output=True)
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
            merge_unsynced_checkpoints(cell, repo_dir)
        except OSError as exc:
            print(f"swarph memory-sync: checkpoints unsynced merge skipped: {exc}", file=sys.stderr)
        _run_checkpoint_maintenance(cell)
        try:
            merge_unsynced_checkpoints(cell, repo_dir)
        except OSError as exc:
            print(f"swarph memory-sync: checkpoints unsynced merge skipped: {exc}", file=sys.stderr)

    files_to_sync = _get_files_to_sync(cell)
    for rel_path, abs_path in files_to_sync:
        is_cp = cfg.enabled and is_checkpoint_rel_path((rel_path,))
        if cfg.enabled and rel_path == "checkpoints.md":
            try:
                synced = has_checkpoints_synced_marker(cell.cwd)
                if not synced and (repo_dir / "checkpoints.md").is_file():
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
            dest.write_text(redacted, encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_dir), "add", str(dest)], check=True)
        except OSError as exc:
            if is_cp:
                print(f"swarph memory-sync: checkpoints sync skipped ({abs_path}): {exc}", file=sys.stderr)
                continue
            raise
        if cfg.enabled and rel_path == "checkpoints.md":
            try:
                if not has_checkpoints_synced_marker(cell.cwd):
                    write_checkpoints_synced_marker(cell.cwd)
            except OSError as exc:
                print(f"swarph memory-sync: checkpoints synced marker skipped: {exc}", file=sys.stderr)

    if cfg.enabled:
        try:
            cp_live = cell.cwd / "checkpoints.md"
            if (
                not cp_live.exists()
                and not cp_live.is_symlink()
                and list_checkpoint_archives(cell.cwd)
            ):
                subprocess.run(
                    ["git", "-C", str(repo_dir), "rm", "-f", "--ignore-unmatch", "checkpoints.md"],
                    check=True,
                    capture_output=True,
                )
        except OSError as exc:
            print(f"swarph memory-sync: checkpoints git-rm check skipped: {exc}", file=sys.stderr)

    diff_check = subprocess.run(["git", "-C", str(repo_dir), "diff", "--cached", "--quiet"])
    if diff_check.returncode != 0:
        ts = datetime.datetime.now(datetime.timezone.utc).strftime('%FT%TZ')
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", f"auto-snapshot {ts}"], check=True, capture_output=True)
        try:
            subprocess.run(["git", "-C", str(repo_dir), "push", "origin", "main"], check=True, capture_output=True)
        except subprocess.CalledProcessError as exc:
            print(f"swarph memory-sync: push failed: {exc}", file=sys.stderr)

    return 0
