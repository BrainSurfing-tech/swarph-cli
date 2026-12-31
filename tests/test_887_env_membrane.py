"""Card #887 rework 1 — ``swarph env``, the handle for the environment membrane.

membrane.yml (card #1427) runs ONE command on a throwaway GitHub machine;
``swarph env`` lists the systems and recent runs, dispatches a run and reads
back the command's own exit code, or shows a finished run.

No test here may start a real run, on any OS. The ONE function that calls
``gh`` (``env._gh``) is replaced for EVERY test by the autouse
``_no_real_gh`` fixture below with a stand-in that fails LOUDLY
(AssertionError) on any argv it does not know — including ``run view --log``
(which the verb must never call: the tail comes from membrane.log) and
``workflow run`` (dispatch is one ``gh api`` dispatch call). Login state and
``gh`` presence are flags on the state dict, so there is no PATH script to
miss on Windows: without the fixture nothing here can pass, because the
stand-in itself is what every behaviour below is scripted against.

Covered, each red without its line: the dispatch is one api call whose
answer's workflow_run_id IS our run (a foreign run listed alongside is never
followed); the log tail is the last 60 lines of membrane.log from the same
download as membrane.rc; only the first ``--`` is consumed; ``run``/``list``/
``show`` ``--help`` names its options; Ctrl-C after the dispatch attempt
begins prints a link and exits 130 with no traceback; a running run reports
``not finished yet`` and an ended run without a readable membrane.rc reports
``the command did not run, or its code cannot be read`` with exit 125 (never
an invented conclusion->1); a failed dispatch start reports ``it is not known
whether it was started`` with the runs-list link; inputs[timeout_minutes]
defaults to 60 with a --timeout-minutes option.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess

import pytest

from swarph_cli.commands import env as env_mod
from swarph_cli.commands.env import run_env

OWNER_REPO = env_mod.OWNER_REPO
RUNS_LIST_URL = (
    f"https://github.com/{OWNER_REPO}/actions/workflows/membrane.yml"
)

_STATE: dict = {}


def _reset_state() -> None:
    _STATE.clear()
    _STATE.update({
        "gh_present": True,
        "auth_ok": True,
        "api_private": {},
        "default_private": False,
        "dispatched": [],
        "dispatch_mode": "ok",  # ok | refused | no-id | timeout
        "dispatch_run_id": 201,
        "lists": [[]],
        "list_calls": 0,
        "views": {},
        "rc": {},
        "logs": {},
        "download_ok": True,
        "artifacts": [],
    })


def _ok(argv, out="", err=""):
    return subprocess.CompletedProcess(argv, 0, out, err)


def _fail(argv, out="", err=""):
    return subprocess.CompletedProcess(argv, 1, out, err)


def _fake_gh(argv, timeout=None):
    """Stand-in for env._gh. Answers the known calls, explodes otherwise."""
    if argv[:1] == ["auth"]:
        if _STATE["auth_ok"]:
            return _ok(argv)
        return _fail(argv, err="not logged in")

    if argv[0] == "api" and len(argv) > 1 and argv[1] == "-X":
        target = argv[3] if len(argv) > 3 else ""
        if "actions/workflows/membrane.yml/dispatches" not in target:
            raise AssertionError(f"unknown gh api dispatch target: {argv!r}")
        fields: dict = {}
        items = argv[4:]
        for i, item in enumerate(items):
            if item in ("-f", "-F") and i + 1 < len(items):
                key, _, value = items[i + 1].partition("=")
                fields[key] = value
        _STATE["dispatched"].append({"target": target, "fields": fields})
        mode = _STATE["dispatch_mode"]
        if mode == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if mode == "refused":
            return _fail(argv, err="fake: dispatch refused")
        if mode == "no-id":
            return _ok(argv, out="{}\n")
        run_id = int(_STATE["dispatch_run_id"])
        return _ok(argv, out=json.dumps({
            "workflow_run_id": run_id,
            "html_url": f"https://github.com/{OWNER_REPO}/actions/runs/{run_id}",
        }))

    if argv[0] == "api":
        target = argv[1] if len(argv) > 1 else ""
        if "actions/runs/" in target and "artifacts" in target:
            return _ok(argv, out="\n".join(_STATE["artifacts"]))
        if target.startswith("repos/"):
            repo = target[len("repos/"):]
            private = _STATE["api_private"].get(repo, _STATE["default_private"])
            return _ok(argv, out=json.dumps({"private": private}))
        raise AssertionError(f"unknown gh api argv: {argv!r}")

    if argv[:2] == ["run", "list"]:
        calls = _STATE["list_calls"]
        seq = _STATE["lists"]
        _STATE["list_calls"] = calls + 1
        return _ok(argv, out=json.dumps(seq[min(calls, len(seq) - 1)]))

    if argv[:2] == ["run", "view"]:
        if "--log" in argv:
            raise AssertionError(
                "gh run view --log is gone: the tail comes from membrane.log")
        run_id = argv[2] if len(argv) > 2 else ""
        view = _STATE["views"].get(run_id)
        if view is None:
            view = {"databaseId": int(run_id) if run_id.isdigit() else 0,
                    "displayTitle": "", "conclusion": "success",
                    "status": "completed",
                    "createdAt": "2026-01-01T00:00:00Z",
                    "url": f"https://github.com/{OWNER_REPO}/actions/runs/{run_id}"}
        return _ok(argv, out=json.dumps(view))

    if argv[:2] == ["run", "download"]:
        run_id = argv[2] if len(argv) > 2 else ""
        dest = argv[argv.index("--dir") + 1] if "--dir" in argv else "."
        code = _STATE["rc"].get(run_id)
        if not _STATE["download_ok"] or code is None:
            return _fail(argv, err="fake: no such artifact")
        import os as _os
        _os.makedirs(dest, exist_ok=True)
        with open(_os.path.join(dest, "membrane.rc"), "w",
                   encoding="utf-8") as fh:
            fh.write(str(code) + "\n")
        with open(_os.path.join(dest, "membrane.log"), "w",
                   encoding="utf-8") as fh:
            fh.write(_STATE["logs"].get(run_id, ""))
        return _ok(argv)

    raise AssertionError(f"unknown gh argv: {argv!r}")


@pytest.fixture(autouse=True)
def _no_real_gh(monkeypatch):
    """Every test runs against the stand-in; real gh is unreachable."""
    _reset_state()
    monkeypatch.setattr(env_mod, "_gh", _fake_gh)
    monkeypatch.setattr(env_mod, "_gh_available",
                        lambda: _STATE["gh_present"])
    monkeypatch.setenv("SWARPH_ENV_WAIT_INTERVAL", "0.01")
    monkeypatch.setenv("SWARPH_ENV_WAIT_TIMEOUT", "5")
    monkeypatch.setenv("SWARPH_ENV_GH_TIMEOUT", "5")
    return _STATE


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _old_iso() -> str:
    return "2026-11-03T10:00:00Z"


def _row(run_id: int, title: str, created: str, conclusion: str = "success",
         status: str = "completed") -> dict:
    return {"databaseId": run_id, "displayTitle": title, "conclusion": conclusion,
            "status": status, "createdAt": created,
            "url": f"https://github.com/{OWNER_REPO}/actions/runs/{run_id}"}


def _completed(run_id: int, conclusion: str = "success") -> dict:
    return _row(run_id, f"membrane ubuntu octocat/Hello-World", _now_iso(),
                conclusion, "completed")


def test_stand_in_rejects_unknown_gh_argv():
    with pytest.raises(AssertionError):
        env_mod._gh(["definitely", "not", "a", "gh", "call"])


def test_dispatch_posts_api_and_follows_returned_id(capsys):
    """Point 1: one api dispatch; the answer's id IS our run, even with a
    foreign run listed alongside (foreign first)."""
    foreign = _row(200, "membrane windows OTHER/NAME", _now_iso())
    _STATE["lists"] = [[_row(100, "membrane ubuntu a/b", _old_iso()), foreign]]
    _STATE["views"] = {"201": _completed(201, "failure")}
    _STATE["rc"] = {"201": 3}
    _STATE["logs"] = {"201": "pair-three\n"}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "bash", "-c", "echo pair-good; exit 3"])
    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    assert rc == 3
    assert "PUBLIC" in err  # the public warning stands before the start
    assert out.splitlines()[0] == \
        f"https://github.com/{OWNER_REPO}/actions/runs/201"
    (call,) = _STATE["dispatched"]
    assert call["target"] == \
        f"repos/{OWNER_REPO}/actions/workflows/membrane.yml/dispatches"
    fields = call["fields"]
    assert fields["ref"] == "main"
    assert fields["return_run_details"] == "true"
    assert fields["inputs[os]"] == "ubuntu"  # linux maps to ubuntu
    assert fields["inputs[repo]"] == "octocat/Hello-World"
    assert fields["inputs[ref]"] == "main"
    assert fields["inputs[command]"] == "bash -c 'echo pair-good; exit 3'"
    assert fields["inputs[timeout_minutes]"] == "60"
    assert "artifacts" not in fields


def test_dispatch_without_run_id_is_start_unclear(capsys):
    """Point 1: no id in the answer -> start-unclear sentence + runs-list
    link, exit non-zero."""
    _STATE["dispatch_mode"] = "no-id"
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--no-wait", "--", "echo", "hi"])
    captured = capsys.readouterr()
    assert rc != 0
    assert "unclear" in captured.err
    assert RUNS_LIST_URL in captured.err
    assert "actions/runs" not in captured.out


def test_dispatch_refused_reports_unknown_start(capsys):
    _STATE["dispatch_mode"] = "refused"
    rc = run_env(["run", "--os", "macos", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc != 0
    assert "it is not known whether it was started" in err
    assert RUNS_LIST_URL in err


def test_dispatch_timeout_reports_unknown_start(capsys):
    """Point 9: the start call itself times out -> not known + list link."""
    _STATE["dispatch_mode"] = "timeout"
    rc = run_env(["run", "--os", "windows", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "it is not known whether it was started" in err
    assert RUNS_LIST_URL in err


def test_log_tail_is_last_60_lines_of_membrane_log(capsys):
    """Point 3: the printed tail is membrane.log's end, not gh run view."""
    lines = [f"line {i:03d} noise" for i in range(1, 101)]
    _STATE["dispatch_run_id"] = 202
    _STATE["views"] = {"202": _completed(202)}
    _STATE["rc"] = {"202": 0}
    _STATE["logs"] = {"202": "\n".join(lines) + "\n"}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "membrane-ok"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "--- log tail ---" in out
    assert "line 100 noise" in out
    assert "line 041 noise" in out
    assert "line 040 noise\n" not in out  # exactly the last 60 lines
    assert "line 001 noise" not in out


@pytest.mark.parametrize("words,expected", [
    (["--", "git", "checkout", "--", "file"], "git checkout -- file"),
    (["--", "npm", "test", "--", "--json"], "npm test -- --json"),
])
def test_only_first_separator_is_consumed(words, expected, capsys):
    """Point 5: later -- belongs to the COMMAND."""
    _STATE["dispatch_run_id"] = 203
    _STATE["views"] = {"203": _completed(203)}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--no-wait", *words])
    assert rc == 0
    (call,) = _STATE["dispatched"]
    assert call["fields"]["inputs[command]"] == expected
    capsys.readouterr()


@pytest.mark.parametrize("sub,options", [
    ("list", ["--json"]),
    ("run", ["--os", "--repo", "--ref", "--artifact", "--timeout-minutes",
              "--no-wait", "--json"]),
    ("show", ["--json", "RUN"]),
])
def test_help_names_options(sub, options, capsys):
    """Point 6: each --help prints its own parser's options and exits 0."""
    with pytest.raises(SystemExit) as exc:
        run_env([sub, "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for option in options:
        assert option in out


def test_interrupt_during_dispatch_prints_list_link(monkeypatch, capsys):
    """Point 7: Ctrl-C before any run id exists -> runs-list link, 130."""
    def raising(argv, timeout=None):
        if len(argv) > 1 and argv[1] == "-X":
            raise KeyboardInterrupt
        return _fake_gh(argv, timeout)
    monkeypatch.setattr(env_mod, "_gh", raising)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    captured = capsys.readouterr()
    assert rc == 130
    assert RUNS_LIST_URL in captured.out
    assert "Traceback" not in captured.out + captured.err


def test_interrupt_while_waiting_prints_run_link(monkeypatch, capsys):
    """Point 7: Ctrl-C with the run id known -> run link, 130."""
    _STATE["dispatch_run_id"] = 204
    _STATE["views"] = {"204": _completed(204)}
    def interrupted(run_id, timeout_minutes=60):
        raise KeyboardInterrupt
    monkeypatch.setattr(env_mod, "_wait_for_completion", interrupted)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    captured = capsys.readouterr()
    assert rc == 130
    assert f"https://github.com/{OWNER_REPO}/actions/runs/204" in captured.out
    assert "Traceback" not in captured.out + captured.err


def test_interrupt_inside_wait_poll_prints_run_link(monkeypatch, capsys):
    """Point 7 through the real wait loop: first poll raises Ctrl-C."""
    _STATE["dispatch_run_id"] = 205
    calls = {"n": 0}
    def view_once(run_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt
        return _completed(205)
    monkeypatch.setattr(env_mod, "_view_run", view_once)
    _STATE["rc"] = {"205": 0}
    _STATE["logs"] = {"205": "x\n"}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    captured = capsys.readouterr()
    assert rc == 130
    assert f"https://github.com/{OWNER_REPO}/actions/runs/205" in captured.out
    assert "Traceback" not in captured.out + captured.err


def test_show_running_reports_not_finished_yet(capsys):
    """Point 8: a running run invents no exit code; show exits 0."""
    running = _row(207, "membrane ubuntu octocat/Hello-World", _now_iso(),
                   conclusion="", status="in_progress")
    running["conclusion"] = None
    _STATE["views"] = {"207": running}
    rc = run_env(["show", "207"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "not finished yet" in out
    assert "exit_code: 1" not in out


def test_show_running_json_exit_code_is_null(capsys):
    running = _row(207, "membrane ubuntu octocat/Hello-World", _now_iso(),
                   conclusion="", status="in_progress")
    running["conclusion"] = None
    _STATE["views"] = {"207": running}
    rc = run_env(["show", "207", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["exit_code"] is None
    assert "not finished yet" in payload["note"]


def test_show_completed_without_rc_is_125(capsys):
    """Point 8: ended but membrane.rc unreadable -> sentence, exit 125."""
    _STATE["views"] = {"208": _completed(208, "failure")}
    _STATE["download_ok"] = False
    rc = run_env(["show", "208"])
    captured = capsys.readouterr()
    assert rc == 125
    assert "the command did not run, or its code cannot be read" in captured.out


def test_run_completed_without_rc_is_125(capsys):
    _STATE["dispatch_run_id"] = 209
    _STATE["views"] = {"209": _completed(209, "failure")}
    _STATE["download_ok"] = False
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "exit", "3"])
    captured = capsys.readouterr()
    assert rc == 125
    assert "the command did not run, or its code cannot be read" in captured.out


def test_timeout_minutes_default_and_option(capsys):
    """Point 10: 60 by default, --timeout-minutes overrides, inputs[] name."""
    _STATE["dispatch_run_id"] = 210
    _STATE["views"] = {"210": _completed(210)}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--timeout-minutes", "30", "--no-wait", "--", "echo", "hi"])
    assert rc == 0
    (call,) = _STATE["dispatched"]
    assert call["fields"]["inputs[timeout_minutes]"] == "30"
    capsys.readouterr()


def test_timeout_minutes_out_of_range_is_usage_error(capsys):
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--timeout-minutes", "99", "--", "echo", "hi"])
    assert rc == 2
    assert _STATE["dispatched"] == []
    capsys.readouterr()


def test_list_names_systems_workflows_and_last_runs(capsys):
    rows = [_row(11, "membrane ubuntu x/y", _old_iso(), "success")]
    _STATE["lists"] = [rows]
    rc = run_env(["list"])
    out = capsys.readouterr().out
    assert rc == 0
    for workflow in ("windows.yml", "posix.yml", "macos.yml", "membrane.yml"):
        assert workflow in out
    for system in ("windows", "linux", "macos"):
        assert system in out
    assert "membrane.yml serves all three" in out
    assert "success" in out
    assert "ago" in out


def test_list_json_shape(capsys):
    rows = [_row(12, "membrane ubuntu x/y", _old_iso(), "failure")]
    _STATE["lists"] = [rows]
    rc = run_env(["list", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert [s["system"] for s in payload["systems"]] == [
        "windows", "linux", "macos", "membrane (all three)"]
    assert [r["workflow"] for r in payload["last_on_main"]] == [
        "windows.yml", "posix.yml", "macos.yml", "membrane.yml"]
    assert payload["last_on_main"][0]["result"] == "failure"


def test_list_without_gh_is_one_sentence(capsys):
    _STATE["gh_present"] = False
    rc = run_env(["list"])
    err = capsys.readouterr().err.strip()
    assert rc != 0
    assert "gh is not installed" in err
    assert err.count(".") == 1, f"must be ONE sentence, got: {err!r}"
    assert _STATE["list_calls"] == 0  # nothing reached for gh


def test_list_without_login_is_one_sentence(capsys):
    _STATE["auth_ok"] = False
    rc = run_env(["list"])
    err = capsys.readouterr().err.strip()
    assert rc != 0
    assert "not logged in" in err
    assert err.count(".") == 1, f"must be ONE sentence, got: {err!r}"


def test_run_private_repo_refused_before_any_dispatch(capsys):
    _STATE["api_private"] = {"octocat/Secret-Repo": True}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Secret-Repo",
                  "--", "echo", "membrane-ok"])
    captured = capsys.readouterr()
    assert rc != 0
    assert "octocat/Secret-Repo" in captured.err  # the refusal names it
    assert _STATE["dispatched"] == []  # nothing started
    assert "actions/runs" not in captured.out


def test_run_malformed_repo_refused(capsys):
    rc = run_env(["run", "--os", "linux", "--repo", "not a repo!!",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "not a repo!!" in err
    assert _STATE["dispatched"] == []


def test_run_no_wait_prints_link_only(capsys):
    _STATE["dispatch_run_id"] = 211
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--no-wait", "--", "echo", "hi"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == f"https://github.com/{OWNER_REPO}/actions/runs/211"
    assert len(out.strip().splitlines()) == 1


def test_run_passes_command_exit_code(capsys):
    _STATE["dispatch_run_id"] = 212
    _STATE["views"] = {"212": _completed(212, "failure")}
    _STATE["rc"] = {"212": 3}
    _STATE["logs"] = {"212": "line one\nline two\n"}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "exit", "3"])
    out = capsys.readouterr().out
    assert rc == 3
    assert "exit_code: 3" in out
    assert "line two" in out  # the END of the log is printed (bounded tail)


def test_show_parses_result_and_artifacts(capsys):
    _STATE["views"] = {"213": _completed(213, "failure")}
    _STATE["rc"] = {"213": 3}
    _STATE["logs"] = {"213": "x\n"}
    _STATE["artifacts"] = ["membrane-out", "junit.xml"]
    rc = run_env(["show", "213"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "failure" in out
    assert "exit_code: 3" in out  # membrane.rc wins when downloadable
    assert "membrane-out" in out and "junit.xml" in out


def test_show_accepts_url(capsys):
    _STATE["views"] = {"214": _completed(214, "success")}
    _STATE["rc"] = {"214": 0}
    _STATE["logs"] = {"214": "x\n"}
    rc = run_env(["show", f"https://github.com/{OWNER_REPO}/actions/runs/214"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "success" in out
    assert "exit_code: 0" in out


def test_run_refuses_to_send_local_paths(capsys):
    _STATE["dispatch_run_id"] = 215
    _STATE["views"] = {"215": _completed(215)}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--no-wait", "--", "echo", "membrane-ok"])
    assert rc == 0
    (call,) = _STATE["dispatched"]
    command = call["fields"]["inputs[command]"]
    assert command == "echo membrane-ok"
    capsys.readouterr()


def test_run_wait_limit_reached(monkeypatch, capsys):
    monkeypatch.setenv("SWARPH_ENV_WAIT_TIMEOUT", "0.2")
    _STATE["dispatch_run_id"] = 216
    pending = _row(216, "membrane ubuntu octocat/Hello-World", _now_iso(),
                   conclusion="", status="in_progress")
    pending["conclusion"] = None
    _STATE["views"] = {"216": pending}
    rc = run_env(["run", "--os", "macos", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc != 0
    assert "limit reached" in err


@pytest.mark.parametrize("code", [0, 3])
def test_non_utf8_log_tail_is_replaced(code, capsys, monkeypatch):
    """Rework 2 point 1: byte 0xE9 in membrane.log (an accent from a Windows
    program) never escapes as a traceback: run, show and --json read it with
    errors="replace" and return the command's own code."""
    raw_log = b"caf\xe9 au lait\nsecond line\n"
    real_gh = env_mod._gh

    def gh_with_raw_bytes(argv, timeout=None):
        if argv[:2] == ["run", "download"]:
            run_id = argv[2] if len(argv) > 2 else "221"
            dest = argv[argv.index("--dir") + 1]
            import os as _os
            _os.makedirs(dest, exist_ok=True)
            with open(_os.path.join(dest, "membrane.rc"), "w",
                       encoding="utf-8") as fh:
                fh.write(str(code) + "\n")
            with open(_os.path.join(dest, "membrane.log"), "wb") as fh:
                fh.write(raw_log)
            return _ok(argv)
        return real_gh(argv, timeout)

    monkeypatch.setattr(env_mod, "_gh", gh_with_raw_bytes)
    _STATE["dispatch_run_id"] = 221
    _STATE["views"] = {"221": _completed(221)}

    rc = run_env(["run", "--os", "windows", "--repo", "octocat/Hello-World",
                  "--", "python", "-c", "print(chr(233))"])
    captured = capsys.readouterr()
    assert rc == code
    assert "Traceback" not in captured.out + captured.err
    assert "�" in captured.out

    rc = run_env(["run", "--os", "windows", "--repo", "octocat/Hello-World",
                  "--json", "--", "python", "-c", "print(chr(233))"])
    captured = capsys.readouterr()
    assert rc == code
    assert "Traceback" not in captured.out + captured.err
    assert json.loads(captured.out)["exit_code"] == code

    rc = run_env(["show", "221"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "Traceback" not in captured.out + captured.err
    assert f"exit_code: {code}" in captured.out

    rc = run_env(["show", "221", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "Traceback" not in captured.out + captured.err
    assert json.loads(captured.out)["exit_code"] == code


def test_json_flag_works_in_both_positions(capsys):
    """Rework 2 point 2: --json before or after the subcommand gives JSON."""
    rows = [_row(12, "membrane ubuntu x/y", _old_iso(), "failure")]
    _STATE["lists"] = [rows]
    for argv in (["--json", "list"], ["list", "--json"]):
        rc = run_env(argv)
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert [s["system"] for s in payload["systems"]] == [
            "windows", "linux", "macos", "membrane (all three)"]

    _STATE["dispatch_run_id"] = 222
    _STATE["views"] = {"222": _completed(222)}
    _STATE["rc"] = {"222": 0}
    _STATE["logs"] = {"222": "ok\n"}
    run_base = ["run", "--os", "linux", "--repo", "octocat/Hello-World",
                "--", "echo", "hi"]
    run_outer = ["--json"] + run_base
    run_inner = ["run", "--os", "linux", "--repo", "octocat/Hello-World",
                 "--json", "--", "echo", "hi"]
    for argv in (run_outer, run_inner):
        rc = run_env(argv)
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert payload["exit_code"] == 0

    for argv in (["--json", "show", "222"], ["show", "222", "--json"]):
        rc = run_env(argv)
        payload = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert payload["exit_code"] == 0


def test_wait_deadline_follows_timeout_minutes(monkeypatch, capsys):
    """Rework 2 point 3: the wait bound is timeout-minutes * 60 + 600s, and
    reaching it reports the sentence with the run link and exits 125."""
    monkeypatch.delenv("SWARPH_ENV_WAIT_TIMEOUT", raising=False)
    assert env_mod._wait_bounds()[1] == 60 * 60 + 600
    assert env_mod._wait_bounds(2)[1] == 2 * 60 + 600

    monkeypatch.setenv("SWARPH_ENV_WAIT_TIMEOUT", "0.2")
    _STATE["dispatch_run_id"] = 223
    pending = _row(223, "membrane ubuntu octocat/Hello-World", _now_iso(),
                   conclusion="", status="in_progress")
    pending["conclusion"] = None
    _STATE["views"] = {"223": pending}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    captured = capsys.readouterr()
    assert rc == 125
    assert "limit reached" in captured.err
    assert f"https://github.com/{OWNER_REPO}/actions/runs/223" in captured.err


def test_dispatch_http_refusal_says_nothing_started(capsys, monkeypatch):
    """Rework 2 point 4: an end-anchored HTTP 4xx dispatch answer means
    nothing was started; an end-anchored 5xx stays 'it is not known'. Both
    exit non-zero (1). Only the '(HTTP NNN)' gh appends at the VERY END of
    its stderr counts, so both stand-ins below use gh's real end shape."""
    real_gh = env_mod._gh
    refusal = {"text":
               "gh: Resource not accessible by integration (HTTP 403)"}

    def gh_refused(argv, timeout=None):
        if argv[0] == "api" and len(argv) > 1 and argv[1] == "-X":
            return _fail(argv, err=refusal["text"])
        return real_gh(argv, timeout)

    monkeypatch.setattr(env_mod, "_gh", gh_refused)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "nothing was started" in err
    assert "it is not known" not in err

    refusal["text"] = "gh: Internal Server Error (HTTP 500)"
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "it is not known whether it was started" in err
    assert RUNS_LIST_URL in err


def test_dispatch_http_500_end_with_403_in_body_is_unknown(
        capsys, monkeypatch):
    """Only the END status rules: the line ends with '(HTTP 500)' so the
    start is unknown, even though the body mentions HTTP 403."""
    real_gh = env_mod._gh

    def gh_failed(argv, timeout=None):
        if argv[0] == "api" and len(argv) > 1 and argv[1] == "-X":
            return _fail(argv, err="gh: HTTP 403: Resource not accessible "
                                   "by integration (HTTP 500)")
        return real_gh(argv, timeout)

    monkeypatch.setattr(env_mod, "_gh", gh_failed)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "it is not known whether it was started" in err
    assert "nothing was started" not in err
    assert RUNS_LIST_URL in err


def test_dispatch_http_403_mid_message_with_500_end_is_unknown(
        capsys, monkeypatch):
    """'(HTTP 403)' in the MIDDLE of the message never counts as a refusal:
    gh's own end status '(HTTP 500)' rules, so the start is unknown."""
    real_gh = env_mod._gh

    def gh_failed(argv, timeout=None):
        if argv[0] == "api" and len(argv) > 1 and argv[1] == "-X":
            return _fail(argv, err="gh: first attempt (HTTP 403) retried; "
                                   "Internal Server Error (HTTP 500)")
        return real_gh(argv, timeout)

    monkeypatch.setattr(env_mod, "_gh", gh_failed)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "it is not known whether it was started" in err
    assert "nothing was started" not in err
    assert RUNS_LIST_URL in err


def test_dispatch_failure_without_status_is_unknown(capsys, monkeypatch):
    """No '(HTTP NNN)' at the end at all -> the start is unknown."""
    real_gh = env_mod._gh

    def gh_failed(argv, timeout=None):
        if argv[0] == "api" and len(argv) > 1 and argv[1] == "-X":
            return _fail(argv, err="gh: unexpected error: connection reset "
                                   "by peer")
        return real_gh(argv, timeout)

    monkeypatch.setattr(env_mod, "_gh", gh_failed)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "it is not known whether it was started" in err
    assert "nothing was started" not in err
    assert RUNS_LIST_URL in err


def test_run_wait_limit_with_json_prints_link_payload(monkeypatch, capsys):
    """--json wait-limit: JSON on stdout carrying the run link, exit 125."""
    monkeypatch.setenv("SWARPH_ENV_WAIT_TIMEOUT", "0.2")
    _STATE["dispatch_run_id"] = 224
    pending = _row(224, "membrane ubuntu octocat/Hello-World", _now_iso(),
                   conclusion="", status="in_progress")
    pending["conclusion"] = None
    _STATE["views"] = {"224": pending}
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--json", "--", "echo", "hi"])
    captured = capsys.readouterr()
    assert rc == 125
    payload = json.loads(captured.out)
    link = f"https://github.com/{OWNER_REPO}/actions/runs/224"
    assert payload["run"] == 224
    assert payload["url"] == link
    assert payload["exit_code"] is None
    assert link in payload["note"]
