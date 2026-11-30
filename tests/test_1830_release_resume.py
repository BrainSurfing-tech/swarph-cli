"""Exercise release resume with real Git trees and offline release services."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="release.sh uses Unix command stubs")
RELEASE = Path(__file__).resolve().parents[1] / "release.sh"
OLD, VERSION = "70.70.70", "70.70.71"


@pytest.fixture
def release_fixture(tmp_path, scenario):
    repo = tmp_path / "checkout"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="file", GIT_AUTHOR_NAME="release-fixture",
               GIT_AUTHOR_EMAIL="release-fixture@example.invalid", GIT_COMMITTER_NAME="release-fixture",
               GIT_COMMITTER_EMAIL="release-fixture@example.invalid", RELEASE_REPO="fixture/repo")

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, env=env, text=True, capture_output=True,
                              check=True).stdout.strip()

    def write_version(version):
        (repo / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
        plugin = repo / "plugins/swarph/.claude-plugin/plugin.json"
        plugin.parent.mkdir(parents=True, exist_ok=True)
        plugin.write_text(json.dumps({"version": version}))
        git("add", ".")
        git("commit", "-qm", f"version {version}")

    git("init", "-b", "main")
    write_version(OLD)
    git("checkout", "-qb", f"release/{VERSION}")
    write_version(VERSION)
    git("commit", "--allow-empty", "-qm", "card trailers")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    if scenario == "wrong-parent":
        write_version("8.0.0")
        wrong_merge = git("commit-tree", f"{head}^{{tree}}", "-p", "HEAD", "-m", "wrong first parent")
        git("update-ref", "refs/heads/main", wrong_merge)
    elif scenario == "merge":
        git("merge", "--no-ff", head, "-m", "merge release")
    else:
        if scenario == "different-tree":
            (repo / "README.md").write_text("Concurrent unreviewed change\n")
            git("add", "README.md")
            git("commit", "-qm", "concurrent change")
        git("merge", "--squash", head)
        git("commit", "-qm", "squash release")
    merge = git("rev-parse", "HEAD")
    assert head != merge
    bare = tmp_path / "origin.git"
    git("clone", "--bare", ".", str(bare))
    git("remote", "add", "origin", bare.as_uri())

    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls"
    units = tmp_path / "units"
    units.write_text("swarph-monitor@fixture.service\n")
    env.update(PATH=f"{bindir}:{os.environ['PATH']}", RELEASE_INSTALL_EPOCH="1",
               RELEASE_UNITS_FILE=str(units), RELEASE_VERIFY_CMD="true", RELEASE_PYPI_SLEEP="0",
               RELEASE_HELPER=str(tmp_path / "absent-release-helper"),
               RELEASE_PIP_SLEEP="0", LOG=str(log), BARE=str(bare), HEAD=head, MERGE=merge,
               SCENARIO=scenario)
    metadata = {"number": 7, "state": "MERGED", "headRefOid": head,
                "mergeCommit": {"oid": merge}, "isCrossRepository": False}
    if scenario == "closed":
        metadata.update(state="CLOSED", mergeCommit=None)
    if scenario == "fork":
        metadata["isCrossRepository"] = True
    if scenario == "missing-commit":
        metadata["mergeCommit"]["oid"] = "b" * 40
    env["PR_LIST"] = json.dumps([] if scenario == "missing" else [metadata])
    commit = git("rev-parse", f"{head}^1") if scenario == "stale-approval" else head
    review = {"state": "APPROVED", "commit_id": commit, "id": 1, "user": {"login": "fixture"}}
    pages = [[review]]
    if scenario == "dismissed":
        pages.append([{**review, "state": "DISMISSED", "id": 2}])
    env.update(REVIEWS=json.dumps(pages), OPEN_REVIEWS=json.dumps([review]))

    def stub(name, body):
        path = bindir / name
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o755)

    stub("gh", '''case "$*" in
  *"pr list"*"--state open"*)
    if [ "$SCENARIO" = open ]; then echo 7; else echo null; fi ;;
  *"pr list"*"--state all"*) [ "$SCENARIO" != open ]; printf '%s\\n' "$PR_LIST" ;;
  *"api --paginate --slurp "*"/reviews"*) printf '%s\\n' "$REVIEWS" ;;
  *"api "*"/reviews"*) [ "$SCENARIO" = open ]; printf '%s\\n' "$OPEN_REVIEWS" ;;
  *"pr view 7"*"headRefOid"*) [ "$SCENARIO" = open ]; echo "$HEAD" ;;
  *"pr view 7"*"mergeCommit"*) [ "$SCENARIO" = open ]; echo "$MERGE" ;;
  *"auth token"*) [ "$SCENARIO" = open ]; echo fixture-token ;;
  *"pr merge 7"*"--match-head-commit $HEAD") [ "$SCENARIO" = open ]; echo merge >> "$LOG" ;;
  *) echo "unexpected gh: $*" >&2; exit 99 ;;
esac
''')
    stub("curl", f'''git --git-dir "$BARE" rev-parse --verify 'refs/tags/v{VERSION}^{{commit}}' >/dev/null
echo pypi >> "$LOG"
echo '{{"releases":{{"{VERSION}":[]}}}}'
''')
    stub("pip", 'echo "pip $*" >> "$LOG"\n')
    stub("sudo", 'echo "sudo $*" >> "$LOG"\n')
    stub("systemctl", 'echo 52\n')
    return repo, env, git, merge, log


@pytest.mark.parametrize(("scenario", "refusal"), [
    ("open", None),
    ("squash", None),
    ("merge", None),
    ("different-tree", "merged tree differs from the approved head"),
    ("wrong-parent", "merge first parent does not hold the previous version"),
    ("closed", "closed without merging"),
    ("missing", "no open or merged release PR"),
    ("fork", "no open or merged release PR"),
    ("stale-approval", "no APPROVED review at head"),
    ("dismissed", "no APPROVED review at head"),
    ("expected-mismatch", "PR head differs from --expected-head"),
    ("missing-commit", "could not read the approved head and merge trees"),
])
def test_release_resume_only_advances_the_approved_tree(release_fixture, scenario, refusal):
    repo, env, git, merge, log = release_fixture
    expected = "a" * 40 if scenario == "expected-mismatch" else env["HEAD"]
    command = ["bash", str(RELEASE), "--resume"]
    if scenario in {"open", "squash", "expected-mismatch"}:
        command += ["--expected-head", expected]
    result = subprocess.run([*command, VERSION],
                            cwd=repo, env=env, text=True, capture_output=True, timeout=20)
    tag = f"refs/tags/v{VERSION}"
    if refusal:
        assert result.returncode == 2 and refusal in result.stderr, result.stdout + result.stderr
        assert not log.exists(), "refusal must precede merge, PyPI, install and restart"
        for args in ((), ("--git-dir", env["BARE"])):
            ref = subprocess.run(["git", *args, "show-ref", "--verify", "--quiet", tag], cwd=repo, env=env)
            assert ref.returncode == 1
        return
    assert result.returncode == 0, result.stderr
    assert git("--git-dir", env["BARE"], "rev-parse", f"{tag}^{{commit}}") == merge
    calls = log.read_text().splitlines()
    if scenario == "open":
        assert calls.pop(0) == "merge"
    pypi, install, restart, *_ = calls
    assert pypi == "pypi"
    assert install.startswith("pip install ") and install.endswith(f" swarph-cli=={VERSION}")
    assert restart.endswith(" restart swarph-monitor@fixture.service")
