"""Card #1445 phase 1b — ``swarph usage``: one pools table + Codex sync.

``swarph usage`` reads ``<state-root>/usage/*.json`` (state root honours
``SWARPH_STATE_ROOT``, else ``~/swarph_state``) and prints one row per
pool+window: pool, used %, resets (UTC and in-hours), read age, burn per
hour when a previous distinct reading exists, plan and producer.
``--json`` emits the same rows as JSON.

``swarph usage sync`` runs the Codex rollout reader, writing
``usage/openai.json`` (atomic; nothing written when no event exists),
and the opencode Go reader, writing ``usage/opencode.json`` from
``/var/lib/swarph-usage/opencode-go.json`` (override with
``--opencode-file`` or ``SWARPH_OPENCODE_USAGE_FILE``). The opencode
document's ``read_at`` is that file body's ``read_at``, not the file
mtime and not the sync clock. A window with no finite numeric percent
(missing, non-numeric, NaN, or Infinity) is omitted, never written as
a fresh zero. Sync refreshes muse.json via `muse usage --json` when Muse
is available; google.json is still written separately by agy's statusline.

Keep ``openai.json`` under the 6h STALE mark by running sync on a user
crontab or a user systemd timer. This package installs neither. Cron's
PATH is ``/usr/bin:/bin``, so both schedule forms call swarph by the
absolute path from ``command -v swarph``. On Lab-ovh that path is
``/home/ubuntu/.local/bin/swarph``. A reading is STALE only when its age
is greater than 6h, so a 4h cadence stays inside the mark:

    0 */4 * * * /home/ubuntu/.local/bin/swarph usage sync

The user timer equivalent is OnCalendar=*-*-* 00/4:00:00 with:

    ExecStart=/home/ubuntu/.local/bin/swarph usage sync

The roster push that ``sync`` performs writes as ONE service identity
named ``quota-writer`` (service_push, quota fields only — never per-peer
or operator credentials); minting it is a commander step.

Burn has no history store today: the table keeps a last-seen snapshot in
the ``.usage-last-seen.json`` dotfile in the usage dir (excluded from the
pool glob by name) and reports burn/hr = (used_now - used_prev) /
read_at-delta-hours for the same pool+window when a previous DISTINCT
reading exists, else blank. A single reading never shows a fabricated
burn. Burn is never negative: a used% drop, a moved window resets_at, or
a changed reading source between snapshot and now blanks the burn and
marks the row RESET (text note, JSON ``reset`` flag). A source change
from null to a value counts as a reset. A used rise with an unchanged or
null resets_at keeps the burn and is not marked RESET. Limit that remains:
a rise right after a reset, with no resets_at to compare, cannot be told
apart from ordinary burn. The snapshot only advances on a strictly newer
reading, so re-showing the same reading carries the last burn forward
instead of blanking it. A change between known plans is PLAN-CHANGED:
burn never compares readings across plans. STALE follows each pool's
cadence threshold. A pool without a working producer shows NO LIVE
PRODUCER even when an older reading exists.
"""

from __future__ import annotations

import argparse
import json
import stat
import os
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from swarph_cli.commands.mesh import (
    _add_common,
    _http_get_json,
    _resolve_self_name,
    _resolve_token,
)
from swarph_cli.usage import (
    SYNC_CRON_LINE,
    SYNC_TIMER_EXECSTART,
    collect_rows,
    default_state_root,
    default_usage_dir,
    load_pool_map,
    load_snapshot,
    render_table,
    rows_to_json,
    save_snapshot,
)
from swarph_cli.usage import generation as _generation
from swarph_cli.usage import timeline as _timeline
from swarph_cli.usage.codex import codex_sessions_dir
from swarph_cli.usage.opencode import opencode_usage_path, write_opencode_json

_OPENCODE_TIMER_MAX_BYTES = 1_000_000  # the live file is about 400 bytes
from swarph_cli.usage import xai
from swarph_cli import usage_roster
from swarph_cli.commands.roster import _http_put_json


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swarph usage",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Keep openai.json under the 6h STALE mark with a user crontab\n"
            "or a user systemd timer. This package installs neither.\n"
            "Cron's PATH is /usr/bin:/bin, so use the absolute path from\n"
            "`command -v swarph` (on Lab-ovh, /home/ubuntu/.local/bin/swarph).\n"
            "A reading is STALE only when its age is greater than 6h, so\n"
            "a 4h cadence stays inside the mark:\n"
            f"    {SYNC_CRON_LINE}\n"
            "    # user timer: OnCalendar=*-*-* 00/4:00:00\n"
            f"    # {SYNC_TIMER_EXECSTART}\n"
        ),
        description="Usage pools table (card #1445): pool, used %, resets, "
                    "read age, burn/hr, plan and producer. STALE follows each pool's producer cadence. "
                    "Changes between known plans show PLAN-CHANGED and reset the burn baseline. "
                    "A pool without a working source shows NO LIVE PRODUCER. "
                    "A source change from null to a value counts as a reset. "
                    "A used rise with an unchanged or null resets_at keeps "
                    "the burn. Limit that remains: a rise right after a "
                    "reset, with no resets_at to compare, cannot be told "
                    "apart from ordinary burn. "
                    "Keep openai.json under the 6h STALE mark with a user "
                    f"crontab line `{SYNC_CRON_LINE}` or a user systemd "
                    "timer OnCalendar=*-*-* 00/4:00:00 whose "
                    f"`{SYNC_TIMER_EXECSTART}` uses the absolute path from "
                    "`command -v swarph`. This package installs neither. "
                    "Timeline definitions: rows sort by (created_at, id); "
                    "rework rk#N groups by (step, task) and counts taken "
                    "rows only (rk#- while untaken); held is taken->closed "
                    "where both timestamps exist (BAD-ORDER when reversed), "
                    "open-held/open-age apply to status open only and are "
                    "measured to --as-of (default now) and marked *; "
                    "commander-held means holder == 'commander'; a peer-day "
                    "row counts when the peer took it or closed it "
                    "(closed_by) that UTC day; an unknown peer is an error, "
                    "a quiet day is an empty success; --day is strict "
                    "YYYY-MM-DD; missing timestamps render '-' and never "
                    "crash.",
    )
    parser.add_argument("action", nargs="?", default="show",
                        choices=("show", "sync", "timeline", "read-grok", "read-xai", "report-run", "record", "capacity", "generation"),
                        help="'show' prints the table (default); 'sync' runs "
                             "the Codex rollout reader into openai.json and "
                             "the opencode Go reader into opencode.json, then "
                             "pushes fresh pool headlines to the roster as the "
                             "quota-writer service identity, then commits one "
                             "atomic usage generation (one SQLite "
                             "generations.db transaction under the "
                             "usage dir; a final 'generation ...' line; "
                             "with --json the last line is the generation "
                             "object, or a null-generation object when "
                             "nothing commits; a push that succeeded is "
                             "never rolled back — a later local failure "
                             "reports the local failure and commits "
                             "nothing); "
                             "'generation' reads the committed generation "
                             "back (strictly read-only; --seq N or --id GENID "
                             "reads one bundle, --list lists commits, --json "
                             "emits rows; --restore-mark/--restore-rotate run "
                             "the SUPPORTED restore procedure — an "
                             "out-of-band raw replacement of "
                             "generations.db is UNSUPPORTED and can re-serve "
                             "old stream:seq tuples); "
                             "'timeline' reads board-obligation history "
                             "(--card N, or --peer P --day YYYY-MM-DD); "
                             "'read-grok' ingests a local credential-free billing export; "
                             "'read-xai' refreshes the xAI API billing snapshot; "
                             "'report-run' appends an attribution entry; 'record' appends local quota readings; "
                             "'capacity' reports work and usage for completed quota windows.")
    parser.add_argument("--pool", help="capacity: include only this pool")
    parser.add_argument("--windows", type=int, help="capacity: latest N completed windows per pool")
    parser.add_argument("--obligations-file", type=Path, help="capacity: offline board obligations export")
    parser.add_argument("--json", action="store_true",
                        help="emit the same rows as JSON.")
    parser.add_argument("--card", type=int, default=None, metavar="N",
                        help="timeline: every obligation row on card N, oldest "
                             "first. Mutually exclusive with --peer/--day.")
    parser.add_argument("--peer", default=None, metavar="PEER",
                        help="timeline: rows PEER took or closed on --day "
                             "(UTC). Requires --day.")
    parser.add_argument("--day", default=None, metavar="YYYY-MM-DD",
                        help="timeline: the UTC calendar day for --peer. "
                             "A row counts when taken_at OR closed_at falls "
                             "in [day 00:00Z, next 00:00Z).")
    parser.add_argument("--as-of", default=None, metavar="TIMESTAMP",
                        help="timeline: the instant open-row ages are measured "
                             "to (default: now, UTC). ISO timestamps only.")
    _add_common(parser)
    parser.add_argument("--state-root", default=None,
                        help="state root holding usage/ "
                             "(default: $SWARPH_STATE_ROOT or ~/swarph_state).")
    parser.add_argument("--codex-sessions", default=None,
                        help="Codex sessions dir for 'sync' "
                             "(default: ~/.codex/sessions).")
    parser.add_argument("--opencode-file", default=None,
                        help="opencode Go usage file for 'sync' "
                             "(default: $SWARPH_OPENCODE_USAGE_FILE or "
                             "/var/lib/swarph-usage/opencode-go.json).")
    parser.add_argument("--dry-run", action="store_true",
                        help="sync: preview the EXISTING usage files — print "
                             "the pool-to-roster PUTs this sync would perform "
                             "and perform ZERO writes of any kind (no HTTP "
                             "writes and no openai/opencode file writes). A "
                             "real run first refreshes the openai/opencode "
                             "readings, so its writes may differ from this "
                             "preview.")
    parser.add_argument("--seq", type=int, default=None, metavar="N",
                        help="generation: read bundle N "
                             "(default: the committed pointer).")
    parser.add_argument("--id", dest="generation_id", default=None,
                        metavar="GENID",
                        help="generation: read the bundle with this "
                             "generation_id (default: the committed "
                             "pointer). Mutually exclusive with --seq.")
    parser.add_argument("--list", action="store_true",
                        help="generation: list committed generations "
                             "(JSON; takes no --seq/--id).")
    parser.add_argument("--restore-mark", action="store_true",
                        help="generation: mark a supported restore "
                             "(refuses sync/view/list until --restore-rotate "
                             "admits the installed backup). Supported "
                             "procedure: (1) stop producers AND consumers "
                             "first; (2) --restore-mark on the SAME "
                             "--state-root; (3) install a CONSISTENT "
                             "backup generations.db out of band (a DB "
                             "taken with WAL handled: a checkpointed "
                             "copy, or the db+-wal+-shm set together, "
                             "never a torn set); (4) --restore-rotate on "
                             "the same root; (5) consumers reconcile + "
                             "rebind to the new current stream before "
                             "resuming. Raw out-of-band replacement is "
                             "unsupported, no rollback detection promised.")
    parser.add_argument("--restore-rotate", action="store_true",
                        help="generation: admit the installed backup "
                             "generations.db under a fresh stream "
                             "(requires --restore-mark; same 5-step "
                             "procedure, step 4: verifies the install, "
                             "refuses future-dated evidence, mints a "
                             "fresh current stream id, keeps restored "
                             "rows under their original ids).")
    parser.add_argument("--team-id", help="read-xai: xAI API team UUID.")
    parser.add_argument("--export-file", help="read-grok: local billing export (default: <state-root>/usage-export/grok-billing.json).")
    parser.add_argument("--key-file", type=Path,
                        help="read-xai: private 0600 Billing-read management key file.")
    parser.add_argument("--provider", help="report-run: metered provider (xai-api).")
    parser.add_argument("--cell", help="report-run: reporting cell.")
    parser.add_argument("--model", help="report-run: model identifier.")
    parser.add_argument("--input-tokens", type=int, help="report-run: input token count.")
    parser.add_argument("--output-tokens", type=int, help="report-run: output token count.")
    parser.add_argument("--cost-usd", help="report-run: this run's cost in USD.")
    return parser


def _usage_dir(state_root) -> Path:
    if state_root:
        return Path(state_root).expanduser() / "usage"
    return default_usage_dir()


def _run_show(args) -> int:
    usage_dir = _usage_dir(args.state_root)
    try:
        pool_map = load_pool_map(usage_dir)
    except (OSError, ValueError) as exc:
        print(f"swarph usage: pool map unreadable: {exc}", file=sys.stderr)
        return 2
    # Commander 2026-12-14: read opencode's hourly timer file at display time, so the
    # row is never older than that file. A missing or unmappable file writes nothing.
    # Card #2126: the two mutations below run under the same .sync.lock flock
    # (blocking, brief) so a concurrent show cannot interleave with sync
    # staging. Behaviour is otherwise identical. When the lock cannot be
    # acquired (notably .sync.lock existing as a directory), show performs
    # NO writes at all — the opencode refresh and the snapshot save are
    # both skipped — and renders from the current disk state, still rc 0.
    # It never falls back to unlocked writes.
    rendered = False
    try:
        with _generation.locked(usage_dir):
            try:
                timer = opencode_usage_path(args.opencode_file)
                st = os.stat(timer)
                # #9259 N1: only a regular file of sane size; a FIFO or /dev/zero would block or never end.
                # shortcut: stat then open is not atomic; only cell-opencode or root can swap the default path.
                if stat.S_ISREG(st.st_mode) and st.st_size <= _OPENCODE_TIMER_MAX_BYTES:
                    write_opencode_json(usage_file=timer, usage_dir=usage_dir)
            except Exception:  # noqa: BLE001 - a bad timer file (OverflowError, RecursionError, ...) must never break show (#9254)
                pass  # the table still renders from the last opencode.json
            now = datetime.now(timezone.utc)
            snapshot = load_snapshot(usage_dir)
            rows = collect_rows(usage_dir=usage_dir, pool_map=pool_map,
                                now=now, snapshot=snapshot)
            save_snapshot(usage_dir, rows, snapshot)
            if args.json:
                print(json.dumps(rows_to_json(rows), indent=2, allow_nan=False))
            else:
                print(render_table(rows), end="")
            rendered = True
    except _generation.GenerationError as exc:
        if rendered:
            # The table already printed; only the lock release failed.
            print(f"swarph usage: {exc}", file=sys.stderr)
            return 1
        print(f"swarph usage: cannot lock {usage_dir}: {exc}; "
              f"rendering from disk without refresh.", file=sys.stderr)
        now = datetime.now(timezone.utc)
        snapshot = load_snapshot(usage_dir)
        rows = collect_rows(usage_dir=usage_dir, pool_map=pool_map,
                            now=now, snapshot=snapshot)
        if args.json:
            print(json.dumps(rows_to_json(rows), indent=2, allow_nan=False))
        else:
            print(render_table(rows), end="")
    return 0


def _null_generation_json(reason: str) -> str:
    """The trailing --json line when a sync commits no generation."""
    return json.dumps({"generation_id": None, "reason": reason})


def _sync_tuple(args, entry) -> dict:
    """The machine-readable sync tuple: canonical ABSOLUTE roots.

    ``state_root``/``usage_dir`` are resolved (never the relative CLI
    spelling) so a handoff to another machine or directory agrees on the
    same state.
    """
    if args.state_root:
        state_root = str(Path(args.state_root).expanduser().resolve())
        usage_dir = str((Path(args.state_root).expanduser().resolve()
                         / "usage"))
    else:
        state_root = str(default_state_root().resolve())
        usage_dir = str((default_state_root().resolve() / "usage"))
    return {"generation_id": entry["generation_id"],
            "seq": entry["seq"],
            "completed_at": entry["completed_at"],
            "digest": entry["content_digest"],
            "record_digest": entry["record_digest"],
            "state_root": state_root,
            "usage_dir": usage_dir}


def _run_sync_legacy(args, usage_dir) -> int:
    """Pre-generations behaviour on platforms without flock/dir-fsync.

    Refresh + push exactly as before generations existed (tolerant
    producers, fail-open unconfigured push), no state check, no commit.
    Remote PUTs are never rolled back: a later local step failing keeps
    the earlier PUTs' effects and the rc reflects the local failure.
    """
    from swarph_cli.usage import muse
    from swarph_cli.usage.codex import write_openai_json
    from swarph_cli.usage.opencode import write_opencode_json
    print("swarph usage sync: generation: unsupported platform, "
          "not committed")
    sessions = codex_sessions_dir(args.codex_sessions)
    result = write_openai_json(sessions_dir=sessions, usage_dir=usage_dir)
    if result is None:
        print("swarph usage sync: no rate_limits event in any "
              f"rollout under {sessions}; wrote nothing.")
    else:
        windows = ", ".join(
            f"{name} {entry['used_percentage']:.1f}%"
            for name, entry in sorted(result["windows"].items()))
        print(f"swarph usage sync: wrote {result['path']} ({windows}).")
    opencode_path = opencode_usage_path(args.opencode_file)
    opencode = write_opencode_json(usage_file=opencode_path,
                                   usage_dir=usage_dir)
    if opencode is None:
        print("swarph usage sync: no mappable opencode usage in "
              f"{opencode_path}; wrote nothing for opencode.")
    else:
        windows = ", ".join(
            f"{name} {entry['used_percentage']:.1f}%"
            for name, entry in sorted(opencode["windows"].items()))
        print(f"swarph usage sync: wrote {opencode['path']} ({windows}).")
    print("swarph usage sync:", muse.refresh(usage_dir))
    status = _roster_push_status(args, usage_dir, dry_run=args.dry_run,
                                 legacy=True)
    return {"PUSH_OK": 0, "PUSH_DISABLED": 0,
            "PUSH_FAILED": 1, "DRY_RUN": 0}[status]


class _SyncOutcome:
    """The computed sync outcome: emitted ONCE after the lock exits.

    ``rc`` is the primary return code, ``entry`` the committed tuple
    dict (None when nothing committed), ``out``/``err`` the buffered
    stdout/stderr lines in order, and ``null_reason`` the --json null
    tuple reason when ``entry`` is None.
    """

    def __init__(self, rc: int, entry=None, *, null_reason: str = ""):
        self.rc = rc
        self.entry = entry
        self.out: list = []
        self.err: list = []
        self.null_reason = null_reason


def _run_sync_body(args, usage_dir, *, usage_dir_preexists: bool,
                   state_root_preexists: bool,
                   created_chain=()) -> _SyncOutcome:
    """The sync work inside the flock: computes an outcome, prints nothing.

    Every return path builds an ``_SyncOutcome``; the SINGLE emit point
    in ``_run_sync`` prints it after the lock context has exited, on
    success AND failure, so a lock-release/close OSError can never
    change rc or add a second JSON outcome.
    """
    from swarph_cli.usage import muse
    from swarph_cli.usage.codex import write_openai_json_strict
    from swarph_cli.usage.opencode import write_opencode_json_strict

    def _fail(rc: int, err: str, null_reason: str) -> _SyncOutcome:
        outcome = _SyncOutcome(rc, None, null_reason=null_reason)
        if err:
            outcome.err.append(err)
        return outcome

    try:
        _generation.check_syncable(usage_dir)
    except _generation.CorruptStateError as exc:
        return _fail(2, f"swarph usage sync: {exc}",
                     "generation state corrupt")
    # started_at is sampled INSIDE the flock.
    started_at = _generation.now()
    try:
        sessions = codex_sessions_dir(args.codex_sessions)
        result = write_openai_json_strict(sessions_dir=sessions,
                                          usage_dir=usage_dir)
    except OSError as exc:
        return _fail(1, "swarph usage sync: refresh failed: cannot write "
                     f"openai.json: {exc}", "refresh failed")
    outcome = _SyncOutcome(0, None)
    if result is None:
        outcome.out.append(
            "swarph usage sync: no rate_limits event in any "
            f"rollout under {sessions}; wrote nothing.")
    else:
        windows = ", ".join(
            f"{name} {entry['used_percentage']:.1f}%"
            for name, entry in sorted(result["windows"].items()))
        outcome.out.append(
            f"swarph usage sync: wrote {result['path']} ({windows}).")
    try:
        opencode_path = opencode_usage_path(args.opencode_file)
        opencode = write_opencode_json_strict(
            usage_file=opencode_path, usage_dir=usage_dir)
    except OSError as exc:
        return _fail(1, "swarph usage sync: refresh failed: cannot write "
                     f"opencode.json: {exc}", "refresh failed")
    if opencode is None:
        outcome.out.append(
            "swarph usage sync: no mappable opencode usage in "
            f"{opencode_path}; wrote nothing for opencode.")
    else:
        windows = ", ".join(
            f"{name} {entry['used_percentage']:.1f}%"
            for name, entry in sorted(opencode["windows"].items()))
        outcome.out.append(
            f"swarph usage sync: wrote {opencode['path']} ({windows}).")
    note = muse.refresh(usage_dir)
    outcome.out.append(f"swarph usage sync: {note}")
    if muse.refresh_failed(note):
        outcome.rc = 1
        outcome.null_reason = "refresh failed"
        outcome.err.append(
            f"swarph usage sync: refresh failed: {note}")
        return outcome
    try:
        pool_map = load_pool_map(usage_dir)
    except (OSError, ValueError) as exc:
        outcome.rc = 1
        outcome.null_reason = "pool map unreadable"
        outcome.err.append(
            f"swarph usage sync: pool map unreadable: {exc}")
        return outcome
    try:
        staged = _generation.stage_inputs(usage_dir, pool_map)
    except _generation.CommitFailedError as exc:
        outcome.rc = 1
        outcome.null_reason = "refresh failed"
        outcome.err.append(f"swarph usage sync: {exc}")
        return outcome
    for line in staged.warnings:
        outcome.err.append(f"swarph usage sync: {line}")
    # The push plan prints its own progress lines; capture them so the
    # single emit point owns every sync line on every path.
    import contextlib
    import io as _io
    push_out, push_err = _io.StringIO(), _io.StringIO()
    with contextlib.redirect_stdout(push_out), contextlib.redirect_stderr(
            push_err):
        status = _roster_push_status(args, usage_dir, dry_run=False,
                                     pool_map=pool_map, staged=staged)
    outcome.out.extend(push_out.getvalue().splitlines())
    outcome.err.extend(push_err.getvalue().splitlines())
    if status == _PushStatus.PUSH_FAILED:
        outcome.rc = 1
        outcome.null_reason = "roster push failed"
        return outcome
    try:
        committed = _generation.commit(
            usage_dir, pool_map, started_at, staged,
            usage_dir_created=not usage_dir_preexists,
            state_root_created=not state_root_preexists,
            created_chain=created_chain)
    except _generation.ClockRegressionError as exc:
        outcome.rc = 2
        outcome.null_reason = "clock regression"
        outcome.err.append(f"swarph usage sync: {exc}")
        return outcome
    except _generation.CorruptStateError as exc:
        outcome.rc = 2
        outcome.null_reason = "generation state corrupt"
        outcome.err.append(f"swarph usage sync: {exc}")
        return outcome
    except _generation.GenerationError as exc:
        outcome.rc = 1
        outcome.null_reason = "commit failed"
        outcome.err.append(f"swarph usage sync: {exc}")
        return outcome
    outcome.entry = committed
    return outcome


def _run_sync(args) -> int:
    """Card #2126: refresh, push-classify, then commit one generation.

    The whole non-dry-run sync runs under the ``.sync.lock`` flock so
    refresh+push+commit serialize. A dry-run takes NO lock: it must
    perform zero writes of any kind, and creating a lock file would be
    one. A corrupt store (or a pending restore) refuses fast (rc 2)
    before any refresh or push work. Producer failures are classified:
    NO_EVIDENCE (no rate_limits event, no mappable opencode usage,
    Muse genuinely unconfigured) still commits with explicit-absence
    evidence; IO_ERROR in ANY producer (unwritable
    openai.json/opencode.json, failed Muse acquisition) is rc 1 with
    no generation. The pool inputs are staged ONCE under the lock
    (bytes in memory) before the push network phase; the push plan and
    the bundle both bind those bytes. If the push succeeded but a
    later local step fails, the rc reflects the local failure and no
    generation commits — remote PUTs are never rolled back.

    On platforms without flock/dir-fsync primitives, sync keeps LEGACY
    behaviour (refresh+push as before generations existed) and prints
    "generation: unsupported platform, not committed".

    Exactly ONE generation outcome per run, EMITTED AFTER THE LOCK
    EXITS on success AND failure: the body above computes an outcome
    object (rc, generation tuple-or-null, buffered lines) and this
    single emit point prints it. A lock-release/close OSError NEVER
    changes rc and never adds a second JSON outcome — it is a stderr
    cleanup note only (finding D).
    """
    usage_dir = _usage_dir(args.state_root)
    if args.dry_run:
        print("swarph usage sync: dry-run: previewing the EXISTING usage "
              "files (a real run first refreshes the openai/opencode and Muse "
              "readings, so its writes may differ); zero writes of any "
              "kind.")
        status = _roster_push_status(args, usage_dir, dry_run=True)
        # In dry-run the only PUSH_FAILED source is an unreadable pool
        # map, which keeps its historic exit code 1 below.
        if args.json:
            print(_null_generation_json(
                "pool map unreadable" if status == _PushStatus.PUSH_FAILED
                else "dry-run"))
        return 1 if status == _PushStatus.PUSH_FAILED else 0
    if not _generation.generations_supported():
        return _run_sync_legacy(args, usage_dir)
    # Finding 4: record pre-lock existence BEFORE acquiring the lock;
    # the commit fsyncs a parent barrier only for dirs created this run.
    usage_dir_preexists = usage_dir.is_dir()
    state_root_preexists = usage_dir.parent.is_dir()
    lock = _generation.locked(usage_dir, collect_release_error=True)
    try:
        with lock:
            outcome = _run_sync_body(
                args, usage_dir,
                usage_dir_preexists=usage_dir_preexists,
                state_root_preexists=state_root_preexists,
                created_chain=tuple(lock.created_dirs))
    except _generation.GenerationError as exc:
        # Only the lock ACQUIRE can raise here (release errors are
        # recorded on the lock, never raised through the outcome path).
        print(f"swarph usage sync: cannot lock {usage_dir}: {exc}",
              file=sys.stderr)
        if args.json:
            print(_null_generation_json("lock failed"))
        return 1
    # Single emit point: buffered lines, then exactly one outcome line.
    for line in outcome.out:
        print(line)
    for line in outcome.err:
        print(line, file=sys.stderr)
    if outcome.entry is not None:
        roots = _sync_tuple(args, outcome.entry)
        print(f"swarph usage sync: generation {outcome.entry['generation_id']} "
              f"seq {outcome.entry['seq']} "
              f"completed_at {outcome.entry['completed_at']} "
              f"digest {outcome.entry['content_digest']} "
              f"state_root {roots['state_root']} "
              f"usage_dir {roots['usage_dir']}")
        if args.json:
            print(json.dumps(roots, allow_nan=False))
    elif args.json:
        print(_null_generation_json(outcome.null_reason))
    if lock.release_error is not None:
        # A release/close failure after the outcome was computed: the
        # primary rc and the single outcome above stand; this is a
        # stderr cleanup note only.
        if outcome.entry is not None:
            print(f"swarph usage sync: warning: cannot release lock "
                  f"{usage_dir}: {lock.release_error} "
                  f"(generation {outcome.entry['generation_id']} "
                  f"is committed)", file=sys.stderr)
        else:
            print(f"swarph usage sync: warning: cannot release lock "
                  f"{usage_dir}: {lock.release_error} "
                  f"(no generation committed)", file=sys.stderr)
    return outcome.rc


def _peer_path_segment(peer: str) -> str:
    """URL-quote one roster path segment (card #1955 item 9).

    Peer names are normally kebab-case, but the write path must not break
    or misroute on a name carrying a reserved character: quote everything
    (safe="") so the peer stays a single path segment.
    """
    return urllib.parse.quote(peer, safe="")


class _PushStatus:
    """Card #2126: roster-push classification (prints and rc unchanged)."""
    PUSH_OK = "PUSH_OK"
    PUSH_DISABLED = "PUSH_DISABLED"
    PUSH_FAILED = "PUSH_FAILED"
    DRY_RUN = "DRY_RUN"


def _roster_push_status(args, usage_dir, *, dry_run, pool_map=None,
                       staged=None, legacy=False):
    """Card #1955: push each fresh pool's headline to its cells' roster rows.

    Exactly ONE PUT /roster/{peer} per peer across all pools (a peer in
    several pools gets one merged write carrying every mapped fresh
    window from all its pools — see usage_roster.plan_roster_writes for
    the headline and tie-break), peer mapping from
    each pool's own cells list only (never guessed, never from provider
    names), written as the ONE quota-writer service identity (quota fields
    only). The peer path segment is URL-quoted. Stale/missing/malformed
    pools get zero writes and one skip line; other pools still sync.
    DISABLED only when the push is wholly unconfigured (no gateway from
    flag/env AND no resolvable token): one skip line, PUSH_DISABLED, so
    the 4h file-sync cron never breaks. Configured-but-unavailable (a
    gateway set but the token unresolvable, a token present but no
    gateway, a token file unreadable, or an explicitly named
    --token-file that cannot be read even with no gateway) is
    PUSH_FAILED — rc 1, no generation — and changes sync rc 0->1 for
    half-configured boxes.
    PUT failures are loud (PUSH_FAILED). --dry-run plans locally and
    performs ZERO HTTP writes (no GET, no PUT — and no token needed).
    Prints are byte-identical to the card #1955 behaviour, except the
    half-configured PUSH_FAILED lines (new explicit wording, no success
    claimed). With staged inputs (card #2126 sync), the plan binds the
    SAME staged bytes the bundle binds — the map is not reloaded after
    the network phase.

    A pushed-then-locally-failed sync never rolls the PUTs back: the rc
    reflects the local failure and no generation commits.
    """
    if staged is None:
        try:
            pool_map = load_pool_map(usage_dir)
        except (OSError, ValueError) as exc:
            print(f"swarph usage sync: pool map unreadable: {exc}",
                  file=sys.stderr)
            return _PushStatus.PUSH_FAILED
    now = datetime.now(timezone.utc)
    if staged is None:
        writes, skips = usage_roster.plan_roster_writes(
            usage_dir=usage_dir, pool_map=pool_map, now=now)
    else:
        writes, skips = usage_roster.plan_roster_writes(
            usage_dir=usage_dir, pool_map=pool_map, now=now,
            documents=staged.documents,
            invalid_names=staged.invalid_names,
            xai_key_map_info=staged.key_map_info)
    for entry in skips:
        print(f"swarph usage sync: pool {entry['pool']}: "
              f"skipped ({entry['reason']}).")
    if dry_run:
        for item in writes:
            print(f"swarph usage sync: dry-run: would PUT "
                  f"/roster/{_peer_path_segment(item['peer'])} "
                  f"{json.dumps(item['body'], sort_keys=True)}")
        if not writes:
            print("swarph usage sync: dry-run: no writes planned.")
        return _PushStatus.DRY_RUN
    if legacy:
        try:
            self_name = _resolve_self_name(args.self_name)
            token = _resolve_token(self_name, args.token_file)
        except RuntimeError as exc:
            print(f"swarph usage sync: roster push skipped: {exc} (the push "
                  f"writes as the quota-writer service identity).",
                  file=sys.stderr)
            return _PushStatus.PUSH_DISABLED
        gateway = (args.gateway or "").rstrip("/")
        if not gateway:
            print("swarph usage sync: roster push skipped: no gateway "
                  "(set MESH_GATEWAY_URL or pass --gateway). The push writes "
                  "as the quota-writer service identity.", file=sys.stderr)
            return _PushStatus.PUSH_DISABLED
    else:
        gateway = (args.gateway or "").rstrip("/")
        token_error: "RuntimeError | None" = None
        self_name = token = None
        try:
            self_name = _resolve_self_name(args.self_name)
            token = _resolve_token(self_name, args.token_file)
        except RuntimeError as exc:
            token_error = exc
        explicit_token = bool(getattr(args, "token_file", None))
        if token_error is not None and not gateway and not explicit_token:
            # Wholly unconfigured: historic fail-open for the 4h cron.
            print(f"swarph usage sync: roster push skipped: {token_error} "
                  f"(the push writes as the quota-writer service identity).",
                  file=sys.stderr)
            return _PushStatus.PUSH_DISABLED
        if token_error is not None and not gateway:
            # An explicitly named token file that cannot be read is
            # configured-but-unavailable even with no gateway: PUSH_FAILED.
            print("swarph usage sync: roster push failed: the named token "
                  f"file cannot be read: {token_error} "
                  f"(no generation committed).", file=sys.stderr)
            return _PushStatus.PUSH_FAILED
        if token_error is not None:
            print("swarph usage sync: roster push failed: a gateway is "
                  f"configured but no token resolves: {token_error} "
                  f"(no generation committed).", file=sys.stderr)
            return _PushStatus.PUSH_FAILED
        if not gateway:
            print("swarph usage sync: roster push failed: a token resolves "
                  "but no gateway is configured (set MESH_GATEWAY_URL or "
                  "pass --gateway; no generation committed).",
                  file=sys.stderr)
            return _PushStatus.PUSH_FAILED
    failed = []
    for item in writes:
        try:
            status, payload = _http_put_json(
                f"{gateway}/roster/{_peer_path_segment(item['peer'])}",
                item["body"], token)
        except Exception as exc:  # never traceback out of the push loop
            print(f"swarph usage sync: PUT /roster/{item['peer']}: "
                  f"failed: {exc}", file=sys.stderr)
            failed.append(item["peer"])
            continue
        if not (isinstance(status, int) and 200 <= status < 300):
            detail = (payload.get("detail", payload)
                      if isinstance(payload, dict) else payload)
            print(f"swarph usage sync: PUT /roster/{item['peer']}: "
                  f"gateway {status}: {detail}", file=sys.stderr)
            failed.append(item["peer"])
            continue
        print(f"swarph usage sync: PUT /roster/{item['peer']} "
              f"(pool {item['pool']}, "
              f"used {item['body']['quota_used_pct']}%).")
    if failed:
        print("swarph usage sync: roster push failed for: "
              f"{', '.join(failed)}", file=sys.stderr)
        return _PushStatus.PUSH_FAILED
    if writes:
        print(f"swarph usage sync: roster push: {len(writes)} write(s).")
    else:
        print("swarph usage sync: roster push: nothing fresh to push.")
    return _PushStatus.PUSH_OK


def _run_generation_restore(args, usage_dir) -> int:
    """The SUPPORTED restore procedure (policy 6): mark, then rotate.

    (1) stop producers AND consumers first; (2) ``--restore-mark`` on
    the SAME ``--state-root`` creates the marker (rc 0; sync/view/list
    refuse rc 2 "restore pending" until the rotate); (3) install a
    CONSISTENT backup generations.db out of band (WAL handled:
    checkpointed copy or db+-wal+-shm together, never a torn set);
    (4) ``--restore-rotate`` on the same root fully verifies the
    install (future-dated evidence refuses rc 2, marker stays) and
    admits it under a FRESH ``current_stream_id`` (rc 0; a corrupt
    install refuses rc 2 and the marker STAYS; an already-applied
    rotation verifies and only clears the marker); (5) consumers
    reconcile + rebind to the new current stream before resuming.
    Both steps run under the sync flock. Restored rows keep their
    ORIGINAL ids; the next sync commits max+1 under the new stream.
    """
    try:
        with _generation.locked(usage_dir):
            if args.restore_mark:
                marker = _generation.mark_restore_pending(usage_dir)
            else:
                result = _generation.rotate_restored(usage_dir)
    except _generation.CorruptStateError as exc:
        print(f"swarph usage generation: {exc}", file=sys.stderr)
        return 2
    except _generation.CommitFailedError as exc:
        print(f"swarph usage generation: {exc}", file=sys.stderr)
        return 1
    except _generation.GenerationError as exc:
        # Includes the double-mark and rotate-without-marker refusals.
        print(f"swarph usage generation: {exc}", file=sys.stderr)
        return 2
    if args.restore_mark:
        print(f"swarph usage generation: restore marked ({marker}); "
              f"sync, view and list now refuse until the rotate.")
        print("swarph usage generation: next: stop everything, install "
              "the consistent backup generations.db out of band, then run: "
              "swarph usage generation --restore-rotate")
        return 0
    if result.get("already_rotated"):
        print(f"swarph usage generation: restore rotated: "
              f"already rotated (stream {result['stream_id']} -> "
              f"{result['current_stream_id']}, "
              f"latest seq {result['latest_seq']} "
              f"unchanged)")
        return 0
    print(f"swarph usage generation: restore rotated: "
          f"stream {result['stream_id']} -> "
          f"{result['current_stream_id']}, "
          f"latest seq {result['latest_seq']} "
          f"(restored rows keep their original ids)")
    return 0


def _run_generation(args) -> int:
    """Card #2126: strictly read-only view of the committed generation.

    Opens the SQLite store ``mode=ro`` (never writes: no opencode
    refresh, no snapshot save, no lock acquisition that creates
    state), runs FULL history verification, and derives rows as a pure
    function of the selected generation. Any validation failure
    returns rc 2 with NOTHING partially emitted (whole-read --list).
    """
    usage_dir = _usage_dir(args.state_root)
    if ((args.restore_mark or args.restore_rotate)
            and (args.list or args.seq is not None
                 or args.generation_id is not None)):
        print("swarph usage generation: --restore-mark/--restore-rotate "
              "take no --list/--seq/--id", file=sys.stderr)
        return 2
    if args.restore_mark and args.restore_rotate:
        print("swarph usage generation: --restore-mark and "
              "--restore-rotate are mutually exclusive", file=sys.stderr)
        return 2
    if not _generation.generations_supported():
        print("swarph usage generation: no committed generation "
              "(unsupported platform)", file=sys.stderr)
        return 2
    if args.restore_mark or args.restore_rotate:
        return _run_generation_restore(args, usage_dir)
    if args.list and (args.seq is not None or args.generation_id is not None):
        print("swarph usage generation: --list takes no --seq/--id",
              file=sys.stderr)
        return 2
    try:
        if args.list:
            print(json.dumps(_generation.list_generations(usage_dir),
                             indent=2, allow_nan=False))
            return 0
        _entry, bundle = _generation.load_committed(
            usage_dir, seq=args.seq, generation_id=args.generation_id)
        rows = _generation.derive_rows(bundle)
    except _generation.GenerationError as exc:
        print(f"swarph usage generation: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        # A non-finite derived value refuses JSON emission (finding B):
        # controlled rc 2, never an Infinity/NaN token or a traceback.
        print(f"swarph usage generation: {exc}", file=sys.stderr)
        return 2
    # Card #2126 A3: the view header names BOTH the origin stream
    # (first era — "stream_id" stays the origin for compat) and the
    # active stream new generations will carry.
    info = {"generation_id": bundle["generation_id"],
            "seq": bundle["seq"],
            "stream_id": bundle["origin_stream_id"],
            "current_stream_id": bundle["current_stream_id"],
            "started_at": bundle["started_at"],
            "completed_at": bundle["completed_at"],
            "digest": bundle["content_digest"],
            "content_digest": bundle["content_digest"],
            "pool_map_digest": bundle["pool_map_digest"],
            "record_digest": bundle["record_digest"],
            "schema_version": bundle["schema_version"],
            "files": _generation.file_facts(bundle)}
    if args.json:
        try:
            print(json.dumps({"generation": info,
                              "rows": rows_to_json(rows)["rows"]},
                             indent=2, allow_nan=False))
        except ValueError as exc:
            print(f"swarph usage generation: {exc}", file=sys.stderr)
            return 2
    else:
        print(f"swarph usage generation {bundle['generation_id']} "
              f"seq {bundle['seq']} completed_at {bundle['completed_at']} "
              f"digest {bundle['content_digest']} "
              f"origin {bundle['origin_stream_id']} "
              f"current {bundle['current_stream_id']}")
        print(render_table(rows), end="")
    return 0


def _gateway_error(status, data):
    detail = data.get("detail", data) if isinstance(data, dict) else data
    print(f"swarph usage timeline: gateway {status or 'unreachable'}: "
          f"{detail}", file=sys.stderr)
    return 1


def _run_timeline(args) -> int:
    """Read-only board-obligation history. GETs only — no write helper is
    imported or called on this path (pinned by the no-write test)."""
    from swarph_cli.commands.board import _obligations_list_url

    if args.card is not None and (args.peer is not None or args.day is not None):
        print("swarph usage timeline: --card is mutually exclusive with "
              "--peer/--day", file=sys.stderr)
        return 2
    if args.card is None and (args.peer is None or args.day is None):
        print("swarph usage timeline: pass --card N or --peer P "
              "--day YYYY-MM-DD", file=sys.stderr)
        return 2
    if args.day is not None:
        try:
            day_start = _timeline.parse_day(args.day)
        except ValueError as exc:
            print(f"swarph usage timeline: {exc}", file=sys.stderr)
            return 2
    else:
        day_start = None
    if args.as_of is not None:
        as_of = _timeline.parse_ts(args.as_of)
        if as_of is None:
            print(f"swarph usage timeline: bad --as-of {args.as_of!r} "
                  f"(ISO timestamps only)", file=sys.stderr)
            return 2
    else:
        as_of = datetime.now(timezone.utc)
    try:
        self_name = _resolve_self_name(args.self_name)
        token = _resolve_token(self_name, args.token_file)
    except RuntimeError as exc:
        print(f"swarph usage timeline: {exc}", file=sys.stderr)
        return 1
    gw = args.gateway.rstrip("/")

    if args.card is not None:
        st, data = _http_get_json(
            _obligations_list_url(gw, card_id=args.card), token)
        if not (st and 200 <= st < 300) or not isinstance(data, dict):
            return _gateway_error(st, data)
        rows = [r for r in (data.get("obligations") or [])
                if isinstance(r, dict) and r.get("card_id") == args.card]
        cst, card = _http_get_json(f"{gw}/board/cards/{args.card}", token)
        if cst == 404:
            print(f"swarph usage timeline: no such card #{args.card}",
                  file=sys.stderr)
            return 1
        if not (cst and 200 <= cst < 300) or not isinstance(card, dict):
            return _gateway_error(cst, card)
        summary = _timeline.summarize(rows, as_of)
        if args.json:
            print(json.dumps(
                _timeline.card_to_json(args.card, rows, as_of, summary),
                indent=2))
        else:
            print(_timeline.render_card(
                args.card, card, rows, as_of, summary))
        return 0
    # Peer-day is ONE unfiltered GET of the same obligations list URL:
    # the endpoint has no closed_by filter (only status/holder/card_id/
    # overdue), and a row the peer closed may be held by someone else, so
    # a holder-filtered fetch would hide exactly the rows (D) adds. The
    # peer filter below is client-side.
    st, data = _http_get_json(_obligations_list_url(gw), token)
    if not (st and 200 <= st < 300) or not isinstance(data, dict):
        return _gateway_error(st, data)
    rows = [r for r in (data.get("obligations") or []) if isinstance(r, dict)]
    if not _timeline.peer_known(rows, args.peer):
        print(f"swarph usage timeline: unknown peer {args.peer!r} "
              f"(no rows held or closed by them)", file=sys.stderr)
        return 1
    entries = _timeline.peer_day_entries(rows, day_start, args.peer)
    if args.json:
        print(json.dumps(
            _timeline.peer_to_json(args.peer, day_start, entries, as_of),
            indent=2))
    else:
        print(_timeline.render_peer(args.peer, day_start, entries, as_of))
    return 0


def run_usage(argv) -> int:
    """Entry point registered as the ``usage`` verb in main._VERB_HANDLERS."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.action == "capacity":
        from swarph_cli.commands.board import _obligations_list_url
        from swarph_cli.usage.capacity import completed, render
        if args.windows is not None and args.windows < 1:
            parser.error("--windows must be positive")
        def checked_rows(data):
            batch = data["obligations"]
            if not isinstance(batch, list) or not all(isinstance(r, dict) and type(r.get("id")) is int
                                                      for r in batch):
                raise ValueError
            return batch

        failed = False
        try:
            if args.obligations_file is not None:
                rows = checked_rows(json.loads(args.obligations_file.read_bytes()))
            else:
                token = _resolve_token(_resolve_self_name(args.self_name), args.token_file)
                cache = {}

                def rows(cells):
                    nonlocal failed
                    result = []
                    for cell in cells:
                        if cell not in cache:
                            url = _obligations_list_url(args.gateway, status="closed", holder=cell)
                            try:
                                status, data = _http_get_json(url, token)
                                if not status or not 200 <= status < 300 or data.get("truncated") is not False:
                                    raise ValueError
                                cache[cell] = checked_rows(data)
                            except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                                cache[cell] = None
                        if cache[cell] is None:
                            failed = True
                            return None
                        result.extend(cache[cell])
                    return result
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            rows = None
            failed = True
        directory = _usage_dir(args.state_root)
        try:
            periods = completed(directory, load_pool_map(directory), rows, now=datetime.now(timezone.utc),
                                pool_name=args.pool, windows=args.windows)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"capacity: invalid pool or history ({type(exc).__name__})", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(periods, indent=2, allow_nan=False))
        else:
            render(periods)
        if failed:
            print("capacity: obligations unavailable for affected pools; no partial counts", file=sys.stderr)
        return int(failed)
    if args.action == "record":
        from swarph_cli.usage.capacity import record
        directory = _usage_dir(args.state_root)
        try:
            n = record(directory, load_pool_map(directory), datetime.now(timezone.utc))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f"swarph usage record: invalid or unreadable usage data ({type(exc).__name__})", file=sys.stderr)
            return 1
        print(f"{n} readings added")
        return 0
    if args.action == "read-grok":
        from swarph_cli.usage import grok
        try:
            grok.ingest(_usage_dir(args.state_root), args.export_file)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RuntimeError):
            print("swarph usage read-grok: invalid or unreadable local export", file=sys.stderr)
            return 1
        return 0
    if args.action == "sync":
        return _run_sync(args)
    if args.action == "generation":
        return _run_generation(args)
    if args.action == "timeline":
        return _run_timeline(args)
    if args.action in ("read-xai", "report-run"):
        try:
            now, directory = datetime.now(timezone.utc), _usage_dir(args.state_root)
            if args.action == "read-xai":
                xai.read_xai(directory, args.team_id, args.key_file, now)
            else:
                xai.report_run(directory, args.provider, args.cell, args.model,
                               args.input_tokens, args.output_tokens, args.cost_usd, now)
        except xai.XaiError as exc:
            print(f"swarph usage {args.action}: {exc}", file=sys.stderr)
            return 1
        return 0
    return _run_show(args)
