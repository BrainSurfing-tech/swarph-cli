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
  [--artifact P]... [--no-wait] -- COMMAND...``
    Dispatch membrane.yml on BrainSurfing-tech/swarph-cli, find OUR OWN run
    (never somebody else's), wait for it, and return the COMMAND's own exit
    code. ``--no-wait`` prints the run link only and exits 0 once the own run
    is identified.

  ``swarph env show RUN``
    RUN is a run id or a URL to one. Prints the result, the exit code
    (membrane.rc when downloadable, else the run conclusion), and the
    artifact names.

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
  * Dispatch is ``gh workflow run membrane.yml`` with ``-f`` values, built as
    an argv list and run with ``shell=False`` — NO shell anywhere here. The
    user's COMMAND words become ONE ``-f command=`` value: they are joined
    with ``shlex.join`` into a single shell line the RUNNER interprets
    (``bash -c`` on the runner), never through a local shell. Words with
    spaces stay one word on the runner because of that quoting.
  * Our own run is found by snapshotting the membrane.yml run ids BEFORE
    dispatch, then polling for a NEW id created at/after the dispatch moment.
    When several new ids appear (somebody else dispatched too), the one whose
    title matches our dispatch (``membrane <os> <repo>``) wins. A bounded wait
    that never sees our run ends as ``limit reached`` with a non-zero exit.
  * Waiting polls ``gh run view``; Ctrl-C while waiting prints the run link
    and exits 130 so the run can be read later with ``swarph env show``.
  * The COMMAND's own exit code comes back as the verb's exit code: from the
    run's ``membrane.rc`` when it downloads, else from the run conclusion
    (``success`` maps to 0, anything else to 1).

Poll bounds default to a 3-minute own-run search and a 55-minute wait (one job
runs at most 60 minutes); the SWARPH_ENV_* variables below exist so the test
suite can shrink them without touching the code.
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


def _find_bounds() -> tuple[float, float]:
    return (
        _env_float("SWARPH_ENV_FIND_INTERVAL", 5.0),
        _env_float("SWARPH_ENV_FIND_TIMEOUT", 180.0),
    )


def _wait_bounds() -> tuple[float, float]:
    return (
        _env_float("SWARPH_ENV_WAIT_INTERVAL", 15.0),
        _env_float("SWARPH_ENV_WAIT_TIMEOUT", 3300.0),
    )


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


def _conclusion_exit(conclusion: str | None) -> int:
    return 0 if conclusion == "success" else 1


def _download_rc(run_id: int | str) -> int | None:
    """The COMMAND's exit code from membrane.rc, or None when not downloadable."""
    tmpdir = tempfile.mkdtemp(prefix="swarph-env-")
    try:
        try:
            proc = _gh([
                "run", "download", str(run_id), "-R", OWNER_REPO,
                "-n", "membrane-out", "--dir", tmpdir,
            ])
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        try:
            raw = open(os.path.join(tmpdir, "membrane.rc"), encoding="utf-8").read()
        except OSError:
            return None
        try:
            code = int(raw.strip())
        except ValueError:
            return None
        return code if 0 <= code <= 255 else None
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


def _log_tail(run_id: int | str, lines: int = 60) -> str | None:
    try:
        proc = _gh(["run", "view", str(run_id), "-R", OWNER_REPO, "--log"])
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    tail = (proc.stdout or "").splitlines()[-lines:]
    return "\n".join(tail)


def cmd_list(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="swarph env list",
        description="The three systems, the workflow behind each, and the last "
                    "main run per workflow with its result and age.",
    )
    p.add_argument("--json", action="store_true",
                   help="Emit the table as JSON instead of human text.")
    args = p.parse_args(argv)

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
            rows.append({"workflow": workflow, "run": last.get("databaseId"),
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


def _parse_show_target(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    match = _RUN_ID_FROM_URL.search(raw)
    if match:
        return int(match.group(1))
    return None


def cmd_show(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="swarph env show",
        description="Show one membrane run: result, exit code (membrane.rc when "
                    "downloadable, else the run conclusion), and artifact names. "
                    "RUN is a run id or a URL to one.",
    )
    p.add_argument("run", help="Run id or https://github.com/.../actions/runs/<id> URL.")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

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
    conclusion = info.get("conclusion") or info.get("status") or "unknown"
    code = _download_rc(run_id)
    if code is None:
        code = _conclusion_exit(info.get("conclusion"))
    names = _artifact_names(run_id)
    if names is None:
        names = []

    if args.json:
        print(json.dumps({"run": run_id, "url": info.get("url") or _run_link(run_id),
                          "result": conclusion, "exit_code": code,
                          "artifacts": names}, indent=2))
        return 0
    print(f"run: {run_id}")
    print(f"url: {info.get('url') or _run_link(run_id)}")
    print(f"result: {conclusion}")
    print(f"exit_code: {code}")
    print("artifacts: " + (", ".join(names) if names else "(none)"))
    return 0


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


def _snapshot_ids() -> set[int] | None:
    rows = _list_runs(WORKFLOW, 50)
    if rows is None:
        return None
    ids: set[int] = set()
    for row in rows:
        try:
            ids.add(int(row["databaseId"]))
        except (KeyError, TypeError, ValueError):
            continue
    return ids


def _find_own_run(before: set[int], os_input: str, repo: str,
                  dispatch_time: dt.datetime) -> tuple[int | None, str | None]:
    """Poll for OUR run: a membrane.yml id absent from the pre-dispatch
    snapshot and created at/after dispatch. A title match
    (``membrane <os> <repo>``) beats any other new id, so a foreign run that
    appears in the same window is never mistaken for ours. Bounded: returns
    (None, None) past the limit — the caller reports ``limit reached``."""
    import time

    interval, limit = _find_bounds()
    skew = dt.timedelta(seconds=10)
    want_title = f"membrane {os_input} {repo}"
    deadline = dispatch_time + dt.timedelta(seconds=limit)
    while True:
        rows = _list_runs(WORKFLOW, 50)
        fresh: list[dict] = []
        if rows:
            for row in rows:
                try:
                    rid = int(row["databaseId"])
                except (KeyError, TypeError, ValueError):
                    continue
                if rid in before:
                    continue
                created = _parse_ts(row.get("createdAt") or "")
                if created is None or created < dispatch_time - skew:
                    continue
                fresh.append(row)
        titled = [r for r in fresh if (r.get("displayTitle") or "") == want_title]
        pool = titled or ([] if any(r.get("displayTitle") for r in fresh) else fresh)
        if pool:
            pool.sort(key=lambda r: r.get("createdAt") or "")
            best = pool[0]
            return int(best["databaseId"]), best.get("url") or _run_link(best["databaseId"])
        if dt.datetime.now(dt.timezone.utc) >= deadline:
            return None, None
        time.sleep(max(0.1, interval))


def _wait_for_completion(run_id: int) -> dict | None:
    """Poll until the run completes. Ctrl-C prints the link and exits 130."""
    import time

    interval, limit = _wait_bounds()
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
        raise SystemExit(130)


def cmd_run(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="swarph env run",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Run one COMMAND on a throwaway GitHub machine via membrane.yml, "
                    "wait for it, and return the COMMAND's own exit code.\n\n"
                    "The COMMAND words become ONE -f command= value (joined with "
                    "shlex.join for the RUNNER's bash -c), never through a local "
                    "shell; no local paths, tokens, or private names may enter "
                    "the command, artifact names, or printed text beyond what was typed.",
    )
    p.add_argument("--os", required=True, choices=("windows", "linux", "macos"),
                   help="Target family; linux is dispatched as the ubuntu workflow input.")
    p.add_argument("--repo", required=True, help="PUBLIC repository as OWNER/NAME.")
    p.add_argument("--ref", default="main", help="Branch, tag or sha (default: main).")
    p.add_argument("--artifact", action="append", default=[],
                   help="A path to return, relative to the checkout; repeatable, "
                        "one per line to the workflow.")
    p.add_argument("--no-wait", action="store_true",
                   help="Print the run link only and exit 0 once our run is found.")
    p.add_argument("--json", action="store_true",
                   help="Emit the final result as JSON (after the public notice).")
    p.add_argument("command", nargs=argparse.REMAINDER,
                   help="The command to run on the machine, after -- .")
    args = p.parse_args(argv)

    command_words = [w for w in (args.command or []) if w != "--"]
    if not command_words:
        print("swarph env run: no COMMAND given; put it after -- .", file=sys.stderr)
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

    os_input = {"windows": "windows", "linux": "ubuntu", "macos": "macos"}[args.os]
    command_value = shlex.join(command_words)

    before = _snapshot_ids()
    if before is None:
        print("swarph env run: the run list could not be read; nothing was started.",
              file=sys.stderr)
        return 1
    dispatch_time = dt.datetime.now(dt.timezone.utc)

    dispatch = ["workflow", "run", WORKFLOW, "-R", OWNER_REPO,
                "-f", f"os={os_input}", "-f", f"repo={repo}",
                "-f", f"ref={args.ref}", "-f", f"command={command_value}"]
    if args.artifact:
        dispatch += ["-f", "artifacts=" + "\n".join(args.artifact)]
    try:
        proc = _gh(dispatch)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"swarph env run: dispatch failed ({exc}); nothing was started.",
              file=sys.stderr)
        return 1
    if proc.returncode != 0:
        print(f"swarph env run: dispatch failed; nothing was started. "
              f"{(proc.stderr or '').strip()}", file=sys.stderr)
        return 1

    run_id, url = _find_own_run(before, os_input, repo, dispatch_time)
    if run_id is None:
        print("swarph env run: limit reached before our own run appeared; "
              "nothing of ours could be identified.", file=sys.stderr)
        return 1
    link = url or _run_link(run_id)

    if args.no_wait:
        print(link)
        return 0

    info = _wait_for_completion(run_id)
    if info is None:
        return 1
    conclusion = info.get("conclusion") or info.get("status") or "unknown"
    code = _download_rc(run_id)
    if code is None:
        code = _conclusion_exit(info.get("conclusion"))

    if args.json:
        print(json.dumps({"run": run_id, "url": link, "result": conclusion,
                          "exit_code": code}, indent=2))
        return code
    print(link)
    print(f"result: {conclusion}  exit_code: {code}")
    tail = _log_tail(run_id)
    if tail is None:
        print("(log unavailable)", file=sys.stderr)
    else:
        print("--- log tail ---")
        print(tail)
    return code


def run_env(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="swarph env",
        description="The environment membrane: run one command on a throwaway "
                    "GitHub machine (Windows, Linux, macOS) for a public repo.",
    )
    p.add_argument("--json", action="store_true",
                   help="JSON output where the subcommand supports it.")
    sub = p.add_subparsers(dest="subcommand")
    sub.add_parser("list", help="Systems, workflows, and the last main run each.")
    sub.add_parser("run", help="Dispatch membrane.yml and read back the exit code.")
    sub.add_parser("show", help="Show one run by id or URL.")
    args, rest = p.parse_known_args(argv)
    if args.json and "--json" not in rest:
        rest = ["--json", *rest]
    if args.subcommand == "list":
        return cmd_list(rest)
    if args.subcommand == "run":
        return cmd_run(rest)
    if args.subcommand == "show":
        return cmd_show(rest)
    p.print_help()
    return 0
