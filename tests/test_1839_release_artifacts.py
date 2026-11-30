"""Exercise the artifact comparator boundary on resume without publishing."""

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest

from test_1830_release_resume import RELEASE, VERSION, release_fixture


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="release.sh uses Unix command stubs")


@pytest.mark.parametrize("scenario, comparator_exit", [
    ("different-tree", 0),
    ("different-tree", 1),
    ("squash", 1),
])
def test_resume_checks_artifacts_only_for_different_trees(release_fixture, scenario, comparator_exit):
    repo, env, git, merge, log = release_fixture
    script = repo / RELEASE.name
    shutil.copyfile(RELEASE, script)
    scripts = repo / "scripts"
    scripts.mkdir()
    shutil.copyfile(RELEASE.parent / "scripts/release_check.py", scripts / "release_check.py")
    args_log = repo / "artifact-comparator-args"
    (scripts / "release_artifacts.py").write_text(
        "import json, pathlib, subprocess, sys\n"
        f"assert not subprocess.check_output(['git', 'tag', '--list', 'v{VERSION}'])\n"
        f"pathlib.Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        f"raise SystemExit({comparator_exit})\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", str(script), "--resume", VERSION],
        cwd=repo, env=env, text=True, capture_output=True, timeout=20,
    )
    if scenario == "different-tree":
        assert args_log.exists(), result.stdout + result.stderr
        assert json.loads(args_log.read_text()) == [env["HEAD"], merge]
    else:
        assert not args_log.exists(), "equal trees must skip the comparator"

    tag = f"refs/tags/v{VERSION}"
    if scenario == "different-tree" and comparator_exit:
        assert result.returncode == 2, result.stdout + result.stderr
        assert "merged tree differs from the approved head" in result.stderr
        assert "release branch" in result.stderr and "main" in result.stderr and "re-review" in result.stderr
        assert not log.exists(), "refusal must precede PyPI, install and restart"
        assert not git("tag", "--list", f"v{VERSION}")
        assert not git("--git-dir", env["BARE"], "tag", "--list", f"v{VERSION}")
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert git("--git-dir", env["BARE"], "rev-parse", f"{tag}^{{commit}}") == merge


@pytest.fixture
def comparator(monkeypatch):
    path = RELEASE.parent / "scripts/release_artifacts.py"
    spec = importlib.util.spec_from_file_location("release_artifacts", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def write_sdist(path, members, *, timestamp=0, mode=0o644):
    with tarfile.open(path, "w:gz") as archive:
        for name, content in members:
            member = tarfile.TarInfo(name)
            member.mode = mode
            member.mtime = timestamp
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))


def write_wheel(path, members, *, year=2020):
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members:
            member = zipfile.ZipInfo(name, date_time=(year, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = 0o100644 << 16
            archive.writestr(member, content)


@pytest.fixture
def output_dirs(tmp_path):
    approved, merged = tmp_path / "approved", tmp_path / "merged"
    approved.mkdir()
    merged.mkdir()
    return approved, merged


def test_container_metadata_and_top_level_wheel_record_do_not_affect_equality(comparator, output_dirs):
    approved, merged = output_dirs
    sdist_name, wheel_name = "sample-1.0.tar.gz", "sample-1.0-py3-none-any.whl"
    sdist = [("sample-1.0/src/sample/__init__.py", b"x = 1"), ("sample-1.0/PKG-INFO", b"Version: 1.0")]
    record = "sample-1.0.dist-info/RECORD"
    wheel = [("sample/__init__.py", b"x = 1"), ("sample-1.0.dist-info/METADATA", b"Version: 1.0")]
    write_sdist(approved / sdist_name, sdist)
    write_sdist(merged / sdist_name, reversed(sdist), timestamp=1000)
    write_wheel(approved / wheel_name, [*wheel, (record, b"old record")])
    write_wheel(merged / wheel_name, [(record, b"new record"), *reversed(wheel)], year=2021)

    assert comparator.compare_outputs(approved, merged) == []


def test_packaged_tests_metadata_source_and_nested_record_are_real_differences(comparator, output_dirs):
    approved, merged = output_dirs
    sdist_name, wheel_name = "sample-1.0.tar.gz", "sample-1.0-py3-none-any.whl"
    sdist_paths = ["tests/test_release.py", "src/sample.egg-info/SOURCES.txt"]
    wheel_paths = ["sample/__init__.py", "sample/nested.dist-info/RECORD"]
    for directory, content in [(approved, b"approved"), (merged, b"changed")]:
        write_sdist(directory / sdist_name, [(f"sample-1.0/{name}", content) for name in sdist_paths])
        write_wheel(directory / wheel_name, [(name, content) for name in wheel_paths])

    differences = comparator.compare_outputs(approved, merged)
    for member in sdist_paths + wheel_paths:
        assert any(diff.endswith(member) and len(diff) > len(member) for diff in differences), differences


def test_missing_output_type_is_not_equivalent(comparator, output_dirs):
    approved, merged = output_dirs
    sdist_name, wheel_name = "sample-1.0.tar.gz", "sample-1.0-py3-none-any.whl"
    for directory in (approved, merged):
        write_sdist(directory / sdist_name, [("sample-1.0/PKG-INFO", b"Version: 1.0")])
    write_wheel(approved / wheel_name, [("sample/__init__.py", b"x = 1")])

    assert comparator.compare_outputs(approved, merged)


def test_executable_mode_of_packaged_member_affects_identity(comparator, tmp_path):
    one, two = tmp_path / "one.tar.gz", tmp_path / "two.tar.gz"
    members = [("sample-1.0/bin/script", b"#!/bin/sh\n")]
    write_sdist(one, members)
    write_sdist(two, members, mode=0o755)

    assert comparator.archive_inventory(one) != comparator.archive_inventory(two)


@pytest.mark.parametrize("members", [
    [("sample-1.0/file", b"old"), ("sample-1.0/file", b"new")],
    [("sample-1.0/../file", b"contents")],
])
def test_sdist_rejects_duplicate_or_unsafe_member_names(comparator, tmp_path, members):
    sdist = tmp_path / "sample-1.0.tar.gz"
    write_sdist(sdist, members)

    with pytest.raises(ValueError):
        comparator.archive_inventory(sdist)


def test_malformed_wheel_is_not_equivalent_to_an_empty_archive(comparator, tmp_path):
    wheel = tmp_path / "sample-1.0-py3-none-any.whl"
    wheel.write_bytes(b"not a wheel")

    with pytest.raises((ValueError, zipfile.BadZipFile)):
        comparator.archive_inventory(wheel)
