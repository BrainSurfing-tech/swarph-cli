"""``swarph env`` — run ONE command on a throwaway GitHub machine. Card #887.

The environment membrane (.github/workflows/membrane.yml, card #1427) starts one
command on a real macOS, Windows or Linux runner, on demand, against a chosen
PUBLIC repository. This verb is the membrane's command-line handle: list the
systems and their recent runs, dispatch a run and read back its exit code, or
show a finished run.

Three subcommands:

  ``swarph env list``
    The three systems, the workflow behind each (windows.yml, posix.yml,
    macos.yml — and membrane.yml, which serves all three), plus the last run
    on main per workflow with its result and age, read through ``gh``.
    Without ``gh`` on PATH, or without a ``gh`` login, this prints ONE
    sentence saying what is missing and exits non-zero.

  ``swarph env run --os windows|linux|macos --repo OWNER/NAME [--ref R]
  [--artifact P]... [--timeout-minutes 60] [--no-wait] -- COMMAND...``
    Dispatch membrane.yml on BrainSurfing-tech/swarph-cli, take OUR run id
    from the dispatch answer (never somebody else's), wait for it, and return
    the COMMAND's own exit code. ``--no-wait`` prints the run link only and
    exits 0 once the run id is known.

  ``swarph env show RUN``
    RUN is a run id or a URL to one. Prints the result, the exit code
    (membrane.rc when downloadable), and the artifact names.

SAFETY, READ THIS BEFORE DISPATCHING (and the command prints it again before
anything starts): the command, its log and its artifacts are PUBLIC. Nothing
of ours may enter the inputs or the logs that become public: no local paths,
no tokens, no private names — in the command wrapping, in artifact names, or
in printed text beyond what the user typed.

HOW THE PIECES MOVE (no new workflow, no new permission, no new dependency —
``gh`` does the calls, each with a time limit per #136):

  * ``linux`` is mapped to the workflow's ``ubuntu`` input; ``windows`` and
    ``macos`` pass through unchanged.
  * The repository must have the plain OWNER/NAME shape and must answer the
    API as a public repository (``private=false``). A malformed name or a
    private (or missing) repository is refused BEFORE any dispatch call, and
    the refusal names the repository.
  * Dispatch is ONE call: ``gh api -X POST
    repos/BrainSurfing-tech/swarph-cli/actions/workflows/membrane.yml/dispatches``
    with ``-f ref=main -F return_run_details=true`` and the workflow inputs as
    ``-f inputs[...]`` values (os, repo, ref, command, artifacts,
    timeout_minutes=60 unless --timeout-minutes says 1-60). The answer's
    ``workflow_run_id`` (plus ``html_url``) IS our run: no list snapshot, no
    list comparison, so a foreign run started in the same second can never be
    mistaken for ours. No id in the answer means the start is unclear: the
    sentence says so with the runs-list link, exit non-zero.
  * The user's COMMAND words become ONE ``-f inputs[command]=`` value: they
    are joined with ``shlex.join`` into a single shell line the RUNNER
    interprets (``bash -c`` on the runner), never through a local shell.
    Words with spaces stay one word on the runner because of that quoting.
    Only the FIRST ``--`` is ours (the separator); every later ``--`` belongs
    to the COMMAND and is passed through untouched.
  * Waiting polls ``gh run view``; Ctrl-C at ANY moment after the dispatch
    attempt begins prints the run link (or the runs-list link when no run id
    is known yet) and exits 130 with no traceback, so the run can be read
    later with ``swarph env show``.
  * The COMMAND's own exit code comes back as the verb's exit code: from the
    run's ``membrane.rc`` when it downloads, else NO invented code. A run
    that has not finished reports ``not finished yet`` (``show`` prints it as
    the exit_code wording, JSON ``null``, and still exits 0 — it answered).
    An ended run whose membrane.rc cannot be read reports ``the command did
    not run, or its code cannot be read`` and exits 125 (chosen deliberately:
    not 0, not 1, not argparse's 2). The printed log tail is the last 60 lines
    of membrane.log from the downloaded membrane-out artifact — never
    ``gh run view --log``.
  * A dispatch GitHub refuses (HTTP 4xx in the answer) reports ``nothing
    was started``, exit 1; a dispatch call that fails or times out reports
    ``it is not known whether it was started``, with the runs-list link,
    exit 1.

Poll bounds follow the job: the wait deadline is --timeout-minutes * 60
plus 600s for queue and check; the SWARPH_ENV_WAIT_* variables below exist
so the test suite can shrink them without touching the code. A wait that
reaches its limit reports the sentence with the run link and exits 125.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

OWNER_REPO = "BrainSurfing-tech/swarph-cli"
WORKFLOW = "membrane.yml"

# Exit code when a run ENDED but its membrane.rc cannot be read (and when the
# start answer carries no run id, the exit is 1 — see _dispatch_run). 125 is
# deliberately none of: 0 (it did not succeed), 1 (that would masquerade as
# the command's own common failure code), 2 (argparse's usage error), 124
# (proc_limit's time-limit code), 130 (interrupted).
UNKNOWN_EXIT_CODE = 125

_RUNS_LIST_URL = (
    f"https://github.com/{OWNER_REPO}/actions/workflows/{WORKFLOW}"
)

_OS_TO_WORKFLOW_INPUT = {"windows": "windows", "linux": "ubuntu", "macos": "macos"}

# The systems list shows, and the workflow behind each. membrane.yml serves
# all three itself; the other three files are the CI checks behind each box.
SYSTEMS = (
    ("windows", "windows.yml"),
    ("linux", "posix.yml"),
    ("macos", "macos.yml"),
    ("membrane (all three)", "membrane.yml"),
)
LIST_WORKFLOWS = ("windows.yml", "posix.yml", "macos.yml", "membrane.yml")

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,39}/[A-Za-z0-9_.-]{1,100}$")
_RUN_ID_FROM_URL = re.compile(r"/runs/(\d+)(?:[/?#]|$)")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _gh_timeout() -> float:
    # Every gh call carries a time limit (#136).
    return _env_float("SWARPH_ENV_GH_TIMEOUT", 30.0)


def _wait_bounds(timeout_minutes: int = 60) -> tuple[float, float]:
    """Wait polling as (interval, deadline-seconds). The deadline follows the
    job: timeout_minutes * 60 plus 600s for queue and check. An explicit
    SWARPH_ENV_WAIT_TIMEOUT overrides the computed deadline (and
    SWARPH_ENV_WAIT_INTERVAL the poll step) so tests can shrink them."""
    interval = _env_float("SWARPH_ENV_WAIT_INTERVAL", 15.0)
    override = os.environ.get("SWARPH_ENV_WAIT_TIMEOUT")
    if override is not None:
        try:
            return interval, float(override)
        except (TypeError, ValueError):
            pass
    return interval, float(timeout_minutes * 60 + 600)


def _gh(argv: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    """Run one gh call. argv list only, shell=False, always with a timeout."""
    return subprocess.run(
        ["gh", *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout if timeout is not None else _gh_timeout(),
        shell=False,
    )


def _gh_available() -> bool:
    return shutil.which("gh") is not None


def _logged_in() -> bool:
    try:
        proc = _gh(["auth", "status", "-h", "github.com"])
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _parse_ts(raw: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None


def _age(raw: str) -> str:
    moment = _parse_ts(raw)
    if moment is None:
        return "age unknown"
    now = dt.datetime.now(dt.timezone.utc)
    seconds = max(0, int((now - moment).total_seconds()))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _run_link(run_id: int | str) -> str:
    return f"https://github.com/{OWNER_REPO}/actions/runs/{run_id}"


def _list_runs(workflow: str, limit: int) -> list[dict] | None:
    """One page of membrane-shaped runs, or None when gh cannot answer."""
    try:
        proc = _gh([
            "run", "list", "-R", OWNER_REPO,
            "--workflow", workflow, "--limit", str(limit),
            "--json", "databaseId,displayTitle,conclusion,status,createdAt,url",
        ])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None
    return rows if isinstance(rows, list) else None


def _view_run(run_id: int | str) -> dict | None:
    try:
        proc = _gh([
            "run", "view", str(run_id), "-R", OWNER_REPO,
            "--json", "databaseId,displayTitle,conclusion,status,url,createdAt",
        ])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        row = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    return row if isinstance(row, dict) else None


def _last_on_main(workflow: str) -> dict | None:
    try:
        proc = _gh([
            "run", "list", "-R", OWNER_REPO,
            "--workflow", workflow, "--branch", "main", "--limit", "1",
            "--json", "databaseId,displayTitle,conclusion,status,createdAt,url",
        ])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list) or not rows:
        return None
    return rows[0]


def _download_membrane_out(run_id: int | str, lines: int = 60,
                           ) -> tuple[int | None, str | None]:
    """membrane.rc code + membrane.log tail from ONE membrane-out download.

    Returns (code, tail): code is None when membrane.rc is missing or
    unreadable (the caller reports "the command did not run, or its code
    cannot be read", exit 125); tail is None when membrane.log is missing.
    Both are read from the SAME tmpdir download — never ``gh run view --log``,
    whose tail is runner checkout noise, not the command's output.
    """
    tmpdir = tempfile.mkdtemp(prefix="swarph-env-")
    try:
        try:
            proc = _gh([
                "run", "download", str(run_id), "-R", OWNER_REPO,
                "-n", "membrane-out", "--dir", tmpdir,
            ])
        except (OSError, subprocess.SubprocessError):
            return None, None
        if proc.returncode != 0:
            return None, None
        try:
            with open(os.path.join(tmpdir, "membrane.rc"),
                      encoding="utf-8", errors="replace") as fh:
                raw_code = fh.read()
            code: int | None = int(raw_code.strip())
            if code is not None and not 0 <= code <= 255:
                code = None
        except (OSError, ValueError, UnicodeError):
            code = None
        try:
            with open(os.path.join(tmpdir, "membrane.log"),
                      encoding="utf-8", errors="replace") as fh:
                tail: str | None = "\n".join(fh.read().splitlines()[-lines:])
        except (OSError, ValueError, UnicodeError):
            tail = None
        return code, tail
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _artifact_names(run_id: int | str) -> list[str] | None:
    try:
        proc = _gh([
            "api", f"repos/{OWNER_REPO}/actions/runs/{run_id}/artifacts",
            "--paginate", "--jq", ".artifacts[].name",
        ])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [line for line in (proc.stdout or "").splitlines() if line.strip()]


def _add_list_args(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("--json", action="store_true",
                   help="Emit the table as JSON instead of human text.")
    return p


def _build_list_parser(
        prog: str = "swarph env list") -> argparse.ArgumentParser:
    return _add_list_args(argparse.ArgumentParser(
        prog=prog,
        description="The three systems, the workflow behind each, and the last "
                    "main run per workflow with its result and age.",
    ))


def _cmd_list_impl(args: argparse.Namespace) -> int:
    if not _gh_available():
        print("swarph env list: gh is not installed, so the runs cannot be read.",
              file=sys.stderr)
        return 1
    if not _logged_in():
        print("swarph env list: gh is not logged in, so the runs cannot be read.",
              file=sys.stderr)
        return 1

    rows = []
    for _system, workflow in (("windows", "windows.yml"), ("linux", "posix.yml"),
                              ("macos", "macos.yml"), ("membrane", "membrane.yml")):
        last = _last_on_main(workflow)
        if last is None:
            rows.append({"workflow": workflow, "run": None, "result": "unknown",
                         "age": "age unknown", "url": None})
        else:
            result = last.get("conclusion") or last.get("status") or "unknown"
            rows.append({"workflow": workflow,
                         "run": last.get("databaseId"),
                         "result": result, "age": _age(last.get("createdAt") or ""),
                         "url": last.get("url")})

    if args.json:
        print(json.dumps({
            "systems": [{"system": s, "workflow": w} for s, w in SYSTEMS],
            "last_on_main": rows,
        }, indent=2))
        return 0

    print("systems (membrane.yml serves all three):")
    for system, workflow in SYSTEMS:
        print(f"  {system:<20} {workflow}")
    print("last run on main per workflow:")
    for row in rows:
        if row["run"] is None:
            print(f"  {row['workflow']:<14} no runs listed")
        else:
            print(f"  {row['workflow']:<14} {row['result']}  {row['age']}  {row['url']}")
    return 0


def cmd_list(argv: list[str]) -> int:
    return _cmd_list_impl(_build_list_parser().parse_args(argv))


def _parse_show_target(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    match = _RUN_ID_FROM_URL.search(raw)
    if match:
        return int(match.group(1))
    return None


def _add_show_args(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("run", metavar="RUN",
                   help="Run id or https://github.com/.../actions/runs/<id> URL.")
    p.add_argument("--json", action="store_true",
                   help="Emit the run as JSON instead of human text.")
    return p


def _build_show_parser(
        prog: str = "swarph env show") -> argparse.ArgumentParser:
    return _add_show_args(argparse.ArgumentParser(
        prog=prog,
        description="Show one membrane run: result, exit code (membrane.rc when "
                    "downloadable), and artifact names. "
                    "RUN is a run id or a URL to one.",
    ))


def _cmd_show_impl(args: argparse.Namespace) -> int:
    if not _gh_available():
        print("swarph env show: gh is not installed, so the run cannot be read.",
              file=sys.stderr)
        return 1
    if not _logged_in():
        print("swarph env show: gh is not logged in, so the run cannot be read.",
              file=sys.stderr)
        return 1

    run_id = _parse_show_target(args.run)
    if run_id is None:
        print(f"swarph env show: {args.run!r} is neither a run id nor a run URL.",
              file=sys.stderr)
        return 2

    info = _view_run(run_id)
    if info is None:
        print(f"swarph env show: run {run_id} could not be read.", file=sys.stderr)
        return 1
    url = info.get("url") or _run_link(run_id)

    if info.get("status") != "completed":
        # Still running (or queued): NO invented exit code. show answers with
        # what it knows and exits 0.
        result = info.get("conclusion") or info.get("status") or "unknown"
        if args.json:
            print(json.dumps({"run": run_id, "url": url, "result": result,
                              "exit_code": None,
                              "note": "not finished yet"}, indent=2))
        else:
            print(f"run: {run_id}")
            print(f"url: {url}")
            print(f"result: {result}")
            print("exit_code: not finished yet")
        return 0

    conclusion = info.get("conclusion") or "unknown"
    code, _tail = _download_membrane_out(run_id)
    names = _artifact_names(run_id)
    if names is None:
        names = []
    if code is None:
        # Ended, but the command's own code is unreadable: no conclusion->1
        # mapping. 125, documented in the module docstring and GUIDE.md.
        if args.json:
            print(json.dumps({"run": run_id, "url": url, "result": conclusion,
                              "exit_code": None, "artifacts": names,
                              "note": "the command did not run, or its code "
                                      "cannot be read"}, indent=2))
            print("swarph env show: the command did not run, or its code "
                  "cannot be read.", file=sys.stderr)
        else:
            print(f"run: {run_id}")
            print(f"url: {url}")
            print(f"result: {conclusion}")
            print("exit_code: the command did not run, or its code cannot be read")
            print("artifacts: " + (", ".join(names) if names else "(none)"))
        return UNKNOWN_EXIT_CODE

    if args.json:
        print(json.dumps({"run": run_id, "url": url,
                          "result": conclusion, "exit_code": code,
                          "artifacts": names}, indent=2))
        return 0
    print(f"run: {run_id}")
    print(f"url: {url}")
    print(f"result: {conclusion}")
    print(f"exit_code: {code}")
    print("artifacts: " + (", ".join(names) if names else "(none)"))
    return 0


def cmd_show(argv: list[str]) -> int:
    return _cmd_show_impl(_build_show_parser().parse_args(argv))


def _repo_is_public(repo: str) -> bool | None:
    """True when the API answers 200 with private=false; False when the repo is
    private, missing, or the call fails. None only when gh itself cannot run."""
    try:
        proc = _gh(["api", f"repos/{repo}"])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return False
    try:
        return json.loads(proc.stdout or "{}").get("private") is False
    except json.JSONDecodeError:
        return False


def _dispatch_run(os_input: str, repo: str, ref: str, command_value: str,
                  artifacts_value: str, timeout_minutes: int,
                  ) -> tuple[int | None, str | None]:
    """Dispatch membrane.yml and return OUR (run_id, url).

    ONE ``gh api`` call posts the workflow dispatch with
    ``-F return_run_details=true``; the answer's ``workflow_run_id`` (+
    ``html_url``) IS our run — no list snapshot, no list comparison, so a
    foreign run started in the same second is never mistaken for ours.
    Prints the failure and returns (None, None) when dispatch fails or when
    the answer carries no run id (the start is unclear); the caller exits 1.
    KeyboardInterrupt is NOT caught here — the caller maps it to 130.
    """
    argv = ["api", "-X", "POST",
            f"repos/{OWNER_REPO}/actions/workflows/{WORKFLOW}/dispatches",
            "-f", "ref=main",
            "-F", "return_run_details=true",
            "-f", f"inputs[os]={os_input}",
            "-f", f"inputs[repo]={repo}",
            "-f", f"inputs[ref]={ref}",
            "-f", f"inputs[command]={command_value}"]
    if artifacts_value:
        argv += ["-f", f"inputs[artifacts]={artifacts_value}"]
    argv += ["-f", f"inputs[timeout_minutes]={timeout_minutes}"]
    try:
        proc = _gh(argv)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"swarph env run: dispatch call failed ({exc}); it is not known "
              f"whether it was started; see {_RUNS_LIST_URL}.", file=sys.stderr)
        return None, None
    if proc.returncode != 0:
        # The status is ONLY the '(HTTP NNN)' gh appends at the VERY END of
        # its stderr line: an end-anchored match on stderr, so 'HTTP 403'
        # text in the middle of the message (or '(HTTP 403)' before gh's own
        # end) never counts as a refusal.
        end_status = re.search(r"\(HTTP (\d{3})\)$",
                               (proc.stderr or "").strip())
        if end_status is not None and end_status.group(1).startswith("4"):
            # GitHub answered with a refusal (4xx): nothing started.
            print(f"swarph env run: dispatch refused; nothing was started. "
                  f"{(proc.stderr or '').strip()}".rstrip(), file=sys.stderr)
            return None, None
        print(f"swarph env run: dispatch failed; it is not known whether it "
              f"was started; see {_RUNS_LIST_URL}. "
              f"{(proc.stderr or '').strip()}".rstrip(), file=sys.stderr)
        return None, None
    try:
        answer = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        answer = {}
    run_id: int | None = None
    url: str | None = None
    if isinstance(answer, dict):
        try:
            run_id = int(answer.get("workflow_run_id"))
        except (TypeError, ValueError):
            run_id = None
        html_url = answer.get("html_url")
        if isinstance(html_url, str) and html_url.startswith("http"):
            url = html_url
    if run_id is None:
        print("swarph env run: the start is unclear (the dispatch answer "
              f"carries no run id); see {_RUNS_LIST_URL}.", file=sys.stderr)
        return None, None
    return run_id, url or _run_link(run_id)


class _Interrupted(Exception):
    """Ctrl-C after the run id is known: link already printed, exit 130."""

    def __init__(self, run_id: int | str) -> None:
        super().__init__(run_id)
        self.run_id = run_id


def _wait_for_completion(run_id: int, timeout_minutes: int = 60,
                         ) -> dict | None:
    """Poll until the run completes. Ctrl-C prints the link, exit via raise.

    Returns the completed run info, or None past the wait limit (the caller
    reports the limit with the ``swarph env show`` follow-up). Raises
    _Interrupted on Ctrl-C after printing the run link and the sentence.
    """
    import time

    interval, limit = _wait_bounds(timeout_minutes)
    deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=limit)
    try:
        while True:
            info = _view_run(run_id)
            if info is not None and info.get("status") == "completed":
                return info
            if dt.datetime.now(dt.timezone.utc) >= deadline:
                print(f"swarph env run: wait limit reached for {_run_link(run_id)}; "
                      f"read it later with swarph env show {run_id}.", file=sys.stderr)
                return None
            time.sleep(max(0.1, interval))
    except KeyboardInterrupt:
        print(f"\n{_run_link(run_id)}", file=sys.stdout)
        print("swarph env run: interrupted while waiting; "
              "the run keeps going without us.", file=sys.stderr)
        raise _Interrupted(run_id)


_RUN_DESCRIPTION = (
    "Run one COMMAND on a throwaway GitHub machine via membrane.yml, "
    "wait for it, and return the COMMAND's own exit code.\n\n"
    "The COMMAND words become ONE -f inputs[command]= value (joined with "
    "shlex.join for the RUNNER's bash -c), never through a local shell; "
    "no local paths, tokens, or private names may enter the command, "
    "artifact names, or printed text beyond what was typed."
)


def _add_run_args(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("--os", required=True, choices=("windows", "linux", "macos"),
                   help="Target family; linux is dispatched as the ubuntu workflow input.")
    p.add_argument("--repo", required=True, help="PUBLIC repository as OWNER/NAME.")
    p.add_argument("--ref", default="main", help="Branch, tag or sha (default: main).")
    p.add_argument("--artifact", action="append", default=[],
                   help="A path to return, relative to the checkout; repeatable, "
                        "one per line to the workflow.")
    p.add_argument("--timeout-minutes", type=int, default=60,
                   help="Job time limit in minutes, 1-60 (default: 60); sent as "
                        "inputs[timeout_minutes].")
    p.add_argument("--no-wait", action="store_true",
                   help="Print the run link only and exit 0 once our run is found.")
    p.add_argument("--json", action="store_true",
                   help="Emit the final result as JSON (after the public notice).")
    p.add_argument("command", nargs=argparse.REMAINDER,
                   help="The command to run on the machine, after -- .")
    return p


def _build_run_parser(
        prog: str = "swarph env run") -> argparse.ArgumentParser:
    return _add_run_args(argparse.ArgumentParser(
        prog=prog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_RUN_DESCRIPTION,
    ))


def _cmd_run_impl(args: argparse.Namespace) -> int:
    # Only the FIRST -- is ours (the separator); every later one belongs to
    # the COMMAND (``git checkout -- file``, ``npm test -- --json``).
    command_words = list(args.command or [])
    if "--" in command_words:
        command_words.remove("--")
    if not command_words:
        print("swarph env run: no COMMAND given; put it after -- .", file=sys.stderr)
        return 2
    if not 1 <= args.timeout_minutes <= 60:
        print(f"swarph env run: --timeout-minutes must be 1-60, "
              f"got {args.timeout_minutes}.", file=sys.stderr)
        return 2

    # BEFORE anything starts: command, log and artifacts are public. Stderr,
    # so stdout stays scriptable (the link alone with --no-wait, JSON with
    # --json) while the warning is still seen on every human run.
    print("NOTE: the command, its log and its artifacts are PUBLIC; "
          "run nothing sensitive.", file=sys.stderr)

    if not _gh_available():
        print("swarph env run: gh is not installed, so nothing was started.",
              file=sys.stderr)
        return 1
    if not _logged_in():
        print("swarph env run: gh is not logged in, so nothing was started.",
              file=sys.stderr)
        return 1

    repo = args.repo.strip()
    if not _REPO_RE.match(repo) or repo.startswith("-") or repo.startswith("./"):
        print(f"swarph env run: {args.repo!r} is not a plain OWNER/NAME; "
              f"nothing was started.", file=sys.stderr)
        return 2

    public = _repo_is_public(repo)
    if public is not True:
        print(f"swarph env run: {repo} is not a public repository; "
              f"nothing was started.", file=sys.stderr)
        return 1

    os_input = _OS_TO_WORKFLOW_INPUT[args.os]
    command_value = shlex.join(command_words)
    artifacts_value = "\n".join(args.artifact)

    run_id: int | None = None
    try:
        run_id, url = _dispatch_run(os_input, repo, args.ref, command_value,
                                    artifacts_value, args.timeout_minutes)
        if run_id is None:
            return 1
        link = url or _run_link(run_id)

        if args.no_wait:
            print(link)
            return 0

        info = _wait_for_completion(run_id, args.timeout_minutes)
        if info is None:
            if args.json:
                last = _view_run(run_id)
                if isinstance(last, dict):
                    result = (last.get("conclusion") or last.get("status")
                              or "unknown")
                else:
                    result = "unknown"
                print(json.dumps({"run": run_id, "url": link,
                                  "result": result, "exit_code": None,
                                  "note": "wait limit reached for "
                                          f"{link}; read it later with "
                                          f"swarph env show {run_id}."},
                                 indent=2))
            return UNKNOWN_EXIT_CODE
        conclusion = info.get("conclusion") or info.get("status") or "unknown"
        code, tail = _download_membrane_out(run_id)
        if code is None:
            # Ended, but the command's own code is unreadable: no
            # conclusion->1 mapping. 125, documented above and in GUIDE.md.
            if args.json:
                print(json.dumps({"run": run_id, "url": link,
                                  "result": conclusion, "exit_code": None,
                                  "note": "the command did not run, or its "
                                          "code cannot be read"}, indent=2))
                print("swarph env run: the command did not run, or its code "
                      "cannot be read.", file=sys.stderr)
            else:
                print(link)
                print(f"result: {conclusion}  exit_code: the command did not "
                      f"run, or its code cannot be read")
            return UNKNOWN_EXIT_CODE

        if args.json:
            print(json.dumps({"run": run_id, "url": link, "result": conclusion,
                              "exit_code": code}, indent=2))
            return code
        print(link)
        print(f"result: {conclusion}  exit_code: {code}")
        if tail is None:
            print("(log unavailable)", file=sys.stderr)
        else:
            print("--- log tail ---")
            print(tail)
        return code
    except _Interrupted:
        return 130
    except KeyboardInterrupt:
        # Ctrl-C at ANY moment after the dispatch attempt begins: the link if
        # the run id is known, else the runs-list link; 130, no traceback.
        link = _run_link(run_id) if run_id is not None else _RUNS_LIST_URL
        print(link)
        print("swarph env run: interrupted; the run keeps going without us. "
              f"Read it later with swarph env show{'' if run_id is None else f' {run_id}'}.",
              file=sys.stderr)
        return 130


def cmd_run(argv: list[str]) -> int:
    return _cmd_run_impl(_build_run_parser().parse_args(argv))


def run_env(argv: list[str]) -> int:
    # Every subparser carries its FULL options (shared _add_*_args helpers),
    # so ``swarph env run --help`` prints the run parser's own help — naming
    # --os, --repo, ... — instead of the outer parser's bare stub.
    p = argparse.ArgumentParser(
        prog="swarph env",
        description="The environment membrane: run one command on a throwaway "
                    "GitHub machine (Windows, Linux, macOS) for a public repo.",
    )
    p.add_argument("--json", action="store_true",
                   help="JSON output where the subcommand supports it.")
    sub = p.add_subparsers(dest="subcommand", metavar="subcommand")
    _add_list_args(sub.add_parser("list",
                                  help="Systems, workflows, and the last main run each."))
    _add_run_args(sub.add_parser("run",
                                 help="Dispatch membrane.yml and read back the exit code.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 description=_RUN_DESCRIPTION))
    _add_show_args(sub.add_parser("show",
                                  help="Show one run by id or URL."))
    args = p.parse_args(argv)
    if args.subcommand is None:
        p.print_help()
        return 0
    # The subparsers each carry their own --json (default False), which
    # overwrites an outer ``swarph env --json`` on the shared namespace:
    # OR the outer value back so both positions spell JSON.
    try:
        sub_at = argv.index(args.subcommand)
    except ValueError:
        sub_at = len(argv)
    if "--json" in argv[:sub_at]:
        args.json = True
    if args.subcommand == "list":
        return _cmd_list_impl(args)
    if args.subcommand == "run":
        return _cmd_run_impl(args)
    if args.subcommand == "show":
        return _cmd_show_impl(args)
    p.print_help()
    return 0
