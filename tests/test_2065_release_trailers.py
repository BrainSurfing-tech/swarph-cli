"""card #2065 — opening a release writes the card trailers and names the card in the PR title."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="release.sh uses Unix command stubs")
ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "release.sh"
# pr-automerge's title rule (CARD_IN_TITLE in lab-orchestrator's tools/pr_automerge.py).
CARD_IN_TITLE = re.compile(r"(?<!\w)card\s*#([1-9]\d*)\b", re.I)


@pytest.fixture
def stage(tmp_path):
    """A throwaway origin, and stand-ins for every command that could leave the machine."""
    src = tmp_path / "origin"
    for path, text in {"pyproject.toml": 'version = "0.0.1"\n',
                       "src/swarph_cli/__init__.py": '__version__ = "0.0.1"\n',
                       "plugins/swarph/.claude-plugin/plugin.json": '{"version": "0.0.1"}\n'}.items():
        (src / path).parent.mkdir(parents=True, exist_ok=True)
        (src / path).write_text(text)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("gh", "sudo", "systemctl", "pip", "curl"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/bash\nprintf "%s\\n" {name} "$@" >> "$CALLS"\n')
        stub.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    units = tmp_path / "units"
    units.write_text("fixture.service\n")
    bare = tmp_path / "bare.git"
    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}", CALLS=str(tmp_path / "calls"),
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file",
               GIT_AUTHOR_NAME="release-fixture", GIT_AUTHOR_EMAIL="release-fixture@example.invalid",
               GIT_COMMITTER_NAME="release-fixture", GIT_COMMITTER_EMAIL="release-fixture@example.invalid",
               RELEASE_REPO="fixture/repo", RELEASE_REMOTE=bare.as_uri(), RELEASE_UNITS_FILE=str(units),
               RELEASE_HELPER=str(tmp_path / "absent-release-helper"), RELEASE_VERIFY_CMD="true",
               RELEASE_INSTALL_EPOCH="1")
    env.pop("SWARPH_SELF", None)
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "base"],
                 ["clone", "-q", "--bare", ".", str(bare)]):
        subprocess.run(["git", *args], cwd=src, env=env, check=True)
    return tmp_path, env


def _release(env, *args, **extra):
    return subprocess.run(["bash", str(RELEASE), *args, "9.9.9"], cwd=ROOT, env={**env, **extra},
                          text=True, capture_output=True, timeout=30)


@pytest.mark.parametrize("args, extra", [
    (["--cell", "fixture-cell"], {}),
    ([], {"SWARPH_SELF": "fixture-cell"}),
    (["--cell", "fixture-cell"], {"SWARPH_SELF": "other-cell"}),
], ids=["cell-flag", "swarph-self", "flag-wins"])
def test_opened_release_passes_the_hosted_trailer_check_and_the_title_rule(stage, args, extra):
    tmp_path, env = stage
    proc = _release(env, "--card", "2065", *args, **extra)
    assert proc.returncode == 0, proc.stderr

    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", "-b", "release/9.9.9", env["RELEASE_REMOTE"], str(checkout)],
                   env=env, check=True)
    check = subprocess.run([sys.executable, str(ROOT / "tools/check_card_trailers.py"), "--head"],
                           cwd=checkout, env=env, text=True, capture_output=True)
    assert check.returncode == 0, check.stdout + check.stderr
    # The hosted check matches any line; git itself reads trailers only at the end of the message.
    trailers = subprocess.run(["git", "log", "-1", "--format=%(trailers)"],
                              cwd=checkout, env=env, text=True, capture_output=True, check=True).stdout
    assert trailers.split("\n")[:2] == ["Swarph-Card: #2065", "Swarph-Cell: fixture-cell"]
    assert not trailers.split("\n", 2)[2].strip()

    calls = (tmp_path / "calls").read_text().splitlines()
    title = calls[calls.index("--title") + 1]
    assert title == "card #2065: release swarph-cli 9.9.9"
    assert CARD_IN_TITLE.findall(title) == ["2065"]


CARD_OK, CELL_OK = ["--card", "2065"], ["--cell", "fixture-cell"]


@pytest.mark.parametrize("args, extra, missing", [
    (CELL_OK, {}, "--card"),
    *(([*CELL_OK, "--card", bad], {}, "--card")
      for bad in ("", "0", "-1", "007", "abc", "12a", "#12", "1.5", "12\n13", "12\n", "1²")),
    (CARD_OK, {}, "--cell"),
    *(([*CARD_OK, "--cell", bad], {"SWARPH_SELF": "fixture-cell"}, "--cell")
      for bad in ("", "-cell", "a\nb", "cell\n", "a b", "a:b", "é")),
    *((CARD_OK, {"SWARPH_SELF": bad}, "--cell") for bad in ("", "-cell", "a\nb", "cell\n")),
])
def test_opening_refuses_before_anything_runs(stage, args, extra, missing):
    tmp_path, env = stage
    git = tmp_path / "bin/git"
    git.write_text('#!/bin/bash\nprintf "%s\\n" git "$@" >> "$CALLS"\nexit 99\n')
    git.chmod(0o755)
    proc = _release(env, *args, **extra)
    assert proc.returncode == 2
    assert len(proc.stderr.splitlines()) == 1 and missing in proc.stderr
    assert not (tmp_path / "calls").exists(), "no clone, commit, push or pull request may come first"


def test_a_flag_without_its_value_says_what_is_missing(stage):
    tmp_path, env = stage
    for flag in ("--card", "--cell"):
        proc = subprocess.run(["bash", str(RELEASE), "9.9.9", flag], env=env, text=True, capture_output=True)
        assert proc.returncode == 2
        assert len(proc.stderr.splitlines()) == 1 and flag in proc.stderr
    assert not (tmp_path / "calls").exists()


def test_resume_and_restart_only_need_no_card_and_no_cell(stage):
    tmp_path, env = stage
    calls = tmp_path / "calls"
    # The stand-in gh answers nothing, so resume ends at its own refusal, after asking for the PR.
    (tmp_path / "bin/gh").write_text('#!/bin/bash\nprintf "%s\\n" gh "$@" >> "$CALLS"\necho "[]"\n')
    resumed = _release(env, "--resume")
    assert calls.read_text().startswith("gh\npr\nlist\n"), resumed.stderr
    assert "--card" not in resumed.stderr and "--cell" not in resumed.stderr
    calls.unlink()
    restarted = _release(env, "--restart-only")
    assert restarted.returncode == 0, restarted.stderr
    assert "sudo\n-n\nsystemctl\nrestart\nfixture.service\n" in calls.read_text()


@pytest.mark.parametrize("args, card, cell", [([], "N", "NAME"), (CARD_OK + CELL_OK, "2065", "fixture-cell")],
                         ids=["without-card", "with-card"])
def test_dry_run_names_the_title_and_the_trailers(stage, args, card, cell):
    tmp_path, env = stage
    proc = _release(env, "--dry-run", *args)
    assert proc.returncode == 0, proc.stderr
    for phrase in (f'"card #{card}: release swarph-cli 9.9.9"', f'"Swarph-Card: #{card}"', f'"Swarph-Cell: {cell}"'):
        assert phrase in proc.stdout, phrase
    assert not (tmp_path / "calls").exists()
