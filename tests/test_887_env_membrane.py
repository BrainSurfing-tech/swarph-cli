"""Card #887 — ``swarph env``, the command handle for the environment membrane.

membrane.yml (card #1427) runs ONE command on a throwaway GitHub machine;
``swarph env`` lists the systems and recent runs, dispatches a run and reads
back the command's own exit code, or shows a finished run. Every ``gh`` call
goes through a stand-in ``gh`` on PATH here (scripted answers, no network),
so each behaviour below is exercised exactly, including the adversarial ones:
our own run found among foreign newer runs, the exit code passed back (0 and
3), no gh on PATH, gh not logged in, the own run never appearing (``limit
reached``), a private repository refused BEFORE any dispatch, ``--no-wait``
printing the link only, and ``show`` parsing result plus artifacts.

The stand-in carries no credential-shaped literal anywhere (nothing to leak:
auth is a boolean, answers are plain JSON), so the fixtures are
scanner-safe from the first commit with no allowlist entry.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
from pathlib import Path

import pytest

from swarph_cli.commands import env as env_mod
from swarph_cli.commands.env import run_env

OWNER_REPO = env_mod.OWNER_REPO

FAKE_GH = """\
#!/usr/bin/env python3
import json, os, sys

state_path = os.environ["SWARPH_FAKE_GH_STATE"]
with open(state_path, encoding="utf-8") as fh:
    state = json.load(fh)

def save():
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh)

argv = sys.argv[1:]
if not argv:
    sys.exit(2)

if argv[0] == "auth":
    sys.exit(0 if state.get("auth_ok", True) else 1)

if argv[0] == "api":
    target = argv[1] if len(argv) > 1 else ""
    if "/artifacts" in target:
        for name in state.get("artifacts", []):
            print(name)
        sys.exit(0)
    if target.startswith("repos/"):
        repo = target[len("repos/"):]
        private = state.get("api_private", {}).get(repo, state.get("default_private", False))
        print(json.dumps({"private": private}))
        sys.exit(0)
    sys.exit(1)

if argv[:2] == ["run", "list"]:
    calls = state.get("list_calls", 0)
    seq = state.get("lists", [[]])
    print(json.dumps(seq[min(calls, len(seq) - 1)]))
    state["list_calls"] = calls + 1
    save()
    sys.exit(0)

if argv[:2] == ["run", "view"]:
    run_id = argv[2] if len(argv) > 2 else ""
    if "--log" in argv:
        sys.stdout.write(state.get("log", ""))
        sys.exit(0)
    view = state.get("views", {}).get(run_id, state.get("default_view"))
    if view is None:
        view = {"databaseId": int(run_id) if run_id.isdigit() else 0,
                "displayTitle": "", "conclusion": "success", "status": "completed",
                "createdAt": "2026-01-01T00:00:00Z",
                "url": "https://github.com/%s/actions/runs/%s" % ("OWNER_REPO", run_id)}
    print(json.dumps(view))
    sys.exit(0)

if argv[:2] == ["run", "download"]:
    run_id = argv[2] if len(argv) > 2 else ""
    dest = argv[argv.index("--dir") + 1] if "--dir" in argv else "."
    rc = state.get("rc", {}).get(run_id, state.get("default_rc"))
    if not state.get("download_ok", True) or rc is None:
        sys.exit(1)
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "membrane.rc"), "w", encoding="utf-8") as fh:
        fh.write(str(rc) + "\\n")
    sys.exit(0)

if argv[:2] == ["workflow", "run"]:
    state.setdefault("dispatched", []).append(argv[2:])
    save()
    if state.get("dispatch_fail"):
        print("fake: dispatch refused", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)

sys.exit(7)
""".replace("OWNER_REPO", OWNER_REPO)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _old_iso() -> str:
    return "2026-11-03T10:00:00Z"


def _row(run_id: int, title: str, created: str, conclusion: str = "success",
         status: str = "completed") -> dict:
    return {"databaseId": run_id, "displayTitle": title, "conclusion": conclusion,
            "status": status, "createdAt": created,
            "url": f"https://github.com/{OWNER_REPO}/actions/runs/{run_id}"}


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    """A scripted gh on PATH. Returns (state_path, bindir)."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    state_path = tmp_path / "gh-state.json"
    state_path.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setenv("SWARPH_FAKE_GH_STATE", str(state_path))
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("SWARPH_ENV_FIND_INTERVAL", "0.01")
    monkeypatch.setenv("SWARPH_ENV_WAIT_INTERVAL", "0.01")
    monkeypatch.setenv("SWARPH_ENV_GH_TIMEOUT", "5")
    return state_path


def _set_state(state_path: Path, **overrides) -> None:
    state_path.write_text(json.dumps(overrides), encoding="utf-8")


def _get_state(state_path: Path) -> dict:
    return json.loads(state_path.read_text(encoding="utf-8"))


def test_list_names_systems_workflows_and_last_runs(fake_gh, capsys):
    rows = [_row(11, "membrane ubuntu x/y", _old_iso(), "success")]
    _set_state(fake_gh, auth_ok=True, lists=[rows])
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


def test_list_json_shape(fake_gh, capsys):
    rows = [_row(12, "membrane ubuntu x/y", _old_iso(), "failure")]
    _set_state(fake_gh, auth_ok=True, lists=[rows])
    rc = run_env(["list", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert [s["system"] for s in payload["systems"]] == [
        "windows", "linux", "macos", "membrane (all three)"]
    assert [r["workflow"] for r in payload["last_on_main"]] == [
        "windows.yml", "posix.yml", "macos.yml", "membrane.yml"]
    assert payload["last_on_main"][0]["result"] == "failure"


def test_list_without_gh_is_one_sentence(tmp_path, monkeypatch, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    rc = run_env(["list"])
    err = capsys.readouterr().err.strip()
    assert rc != 0
    assert "gh is not installed" in err
    assert err.count(".") == 1, f"must be ONE sentence, got: {err!r}"


def test_list_without_login_is_one_sentence(fake_gh, capsys):
    _set_state(fake_gh, auth_ok=False)
    rc = run_env(["list"])
    err = capsys.readouterr().err.strip()
    assert rc != 0
    assert "not logged in" in err
    assert err.count(".") == 1, f"must be ONE sentence, got: {err!r}"


def _book_own_run(state_path: Path, own_id: int = 103) -> None:
    now = _now_iso()
    snapshot = [_row(100, "membrane ubuntu a/b", _old_iso()),
                _row(101, "membrane macos a/b", _old_iso())]
    foreign = _row(102, "membrane windows OTHER/NAME", now)
    own = _row(own_id, f"membrane ubuntu octocat/Hello-World", now)
    _set_state(
        state_path, auth_ok=True,
        lists=[snapshot, snapshot + [foreign, own]],
        views={str(own_id): dict(own, conclusion="success", status="completed")},
        log="ok\nmembrane-ok\n",
        default_rc="0",
        artifacts=["membrane-out"],
    )


def test_run_finds_own_run_among_foreign_newer_runs(fake_gh, capsys):
    _book_own_run(fake_gh, own_id=103)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--no-wait", "--", "echo", "membrane-ok"])
    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    state = _get_state(fake_gh)
    assert rc == 0
    assert out.strip() == f"https://github.com/{OWNER_REPO}/actions/runs/103"
    assert "PUBLIC" in err
    assert len(state["dispatched"]) == 1
    dispatched = state["dispatched"][0]
    assert "-f" in dispatched
    assert "os=ubuntu" in dispatched  # linux maps to the ubuntu workflow input
    f_vals = [dispatched[i + 1] for i, a in enumerate(dispatched)
              if a == "-f" and i + 1 < len(dispatched)]
    cmd_vals = [v[len("command="):] for v in f_vals if v.startswith("command=")]
    assert cmd_vals == ["echo membrane-ok"]  # ONE -f value, never a local shell


@pytest.mark.parametrize("code,conclusion", [(0, "success"), (3, "failure")])
def test_run_passes_command_exit_code(fake_gh, capsys, code, conclusion):
    now = _now_iso()
    own = _row(104, "membrane ubuntu octocat/Hello-World", now)
    _set_state(
        fake_gh, auth_ok=True,
        lists=[[_row(100, "membrane ubuntu a/b", _old_iso())],
               [_row(100, "membrane ubuntu a/b", _old_iso()), own]],
        views={"104": dict(own, conclusion=conclusion, status="completed")},
        log="line one\nline two\n",
        default_rc=str(code),
        artifacts=["membrane-out"],
    )
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "exit", str(code)] if code else
                 ["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--", "echo", "membrane-ok"])
    out = capsys.readouterr().out
    assert rc == code
    assert f"exit_code: {code}" in out
    assert "line two" in out  # the END of the log is printed (bounded tail)


def test_run_private_repo_refused_before_any_dispatch(fake_gh, capsys):
    _set_state(fake_gh, auth_ok=True,
               api_private={"octocat/Secret-Repo": True}, lists=[[]])
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Secret-Repo",
                  "--", "echo", "membrane-ok"])
    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    state = _get_state(fake_gh)
    assert rc != 0
    assert "octocat/Secret-Repo" in err  # the refusal names the repository
    assert state.get("dispatched", []) == []  # nothing started
    assert "actions/runs" not in out


def test_run_malformed_repo_refused(fake_gh, capsys):
    _set_state(fake_gh, auth_ok=True, lists=[[]])
    rc = run_env(["run", "--os", "linux", "--repo", "not a repo!!",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    state = _get_state(fake_gh)
    assert rc == 2
    assert "not a repo!!" in err
    assert state.get("dispatched", []) == []


def test_run_limit_reached_when_own_run_never_appears(fake_gh, capsys, monkeypatch):
    monkeypatch.setenv("SWARPH_ENV_FIND_TIMEOUT", "0.2")
    old = [_row(100, "membrane ubuntu a/b", _old_iso())]
    _set_state(fake_gh, auth_ok=True, lists=[old])
    rc = run_env(["run", "--os", "macos", "--repo", "octocat/Hello-World",
                  "--", "echo", "hi"])
    err = capsys.readouterr().err
    assert rc != 0
    assert "limit reached" in err


def test_run_no_wait_prints_link_only(fake_gh, capsys):
    _book_own_run(fake_gh, own_id=105)
    state = _get_state(fake_gh)
    state["lists"][1] = [state["lists"][0][0], state["lists"][0][1],
                         _row(105, "membrane ubuntu octocat/Hello-World", _now_iso())]
    _set_state(fake_gh, **state)
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--no-wait", "--", "echo", "hi"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == f"https://github.com/{OWNER_REPO}/actions/runs/105"
    assert len(out.strip().splitlines()) == 1


def test_show_parses_result_and_artifacts(fake_gh, capsys):
    info = _row(106, "membrane ubuntu octocat/Hello-World", _old_iso(), "failure")
    info["status"] = "completed"
    _set_state(fake_gh, auth_ok=True, views={"106": info},
               default_rc="3", artifacts=["membrane-out", "junit.xml"],
               log="x\n")
    rc = run_env(["show", "106"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "failure" in out
    assert "exit_code: 3" in out  # membrane.rc wins when downloadable
    assert "membrane-out" in out and "junit.xml" in out


def test_show_accepts_url_and_falls_back_to_conclusion(fake_gh, capsys):
    info = _row(107, "membrane macos octocat/Hello-World", _old_iso(), "success")
    info["status"] = "completed"
    _set_state(fake_gh, auth_ok=True, views={"107": info},
               download_ok=False, artifacts=[])
    rc = run_env(["show", f"https://github.com/{OWNER_REPO}/actions/runs/107"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "success" in out
    assert "exit_code: 0" in out  # else the run conclusion


def test_run_refuses_to_send_local_paths(fake_gh, capsys, tmp_path):
    _book_own_run(fake_gh, own_id=108)
    secret = tmp_path / "local.txt"
    secret.write_text("do not exfiltrate", encoding="utf-8")
    rc = run_env(["run", "--os", "linux", "--repo", "octocat/Hello-World",
                  "--no-wait", "--", "echo", "membrane-ok"])
    assert rc == 0
    dispatched = " ".join(_get_state(fake_gh)["dispatched"][0])
    assert str(tmp_path) not in dispatched
    assert "do not exfiltrate" not in dispatched
