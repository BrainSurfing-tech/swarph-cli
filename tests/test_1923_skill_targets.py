"""Exercise the skill magnet through the consent prompt, with no live install roots."""
import io
import sys

import pytest

from swarph_cli.commands import add


URI = "swarph://skill/swarph-builtin/swarph-intro"
PIN = "#c4d74d22f608ec0b009a6ff01890a17f22af0091d24c2b14497a7e6e39d23a3b"
ROOTS = {"claude": ".claude/skills", "codex": ".agents/skills",
         "antigravity": ".gemini/antigravity-cli/skills"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("SWARPH_SELF", raising=False)
    monkeypatch.chdir(tmp_path)
    # Older builds cache this path at import. Never let a baseline run write to a real home.
    monkeypatch.setattr(add, "_DEFAULT_SKILLS_HOME", tmp_path / ROOTS["claude"], raising=False)
    return tmp_path


def manifest(path, provider):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"name: test-cell\nrole: test-cell\ncwd: .\nprovider: {provider}\n",
                    encoding="utf-8")


@pytest.mark.parametrize("provider", ROOTS)
def test_cell_selects_just_one_skill_root(home, provider):
    manifest(home / "cell.yaml", provider)
    assert add.run_add([URI + PIN, "--yes"]) == 0
    assert list(home.rglob("SKILL.md")) == [home / ROOTS[provider] / "swarph-intro/SKILL.md"]


@pytest.mark.parametrize("provider", ROOTS)
@pytest.mark.parametrize("case", ["mismatch", "declined", "consented-unpinned", "untrusted"])
def test_common_install_gates(home, monkeypatch, provider, case):
    manifest(home / "cell.yaml", provider)
    if case == "mismatch":
        args = [URI + "#" + "0" * 64, "--yes"]
    elif case == "untrusted":
        args = [URI.replace("swarph-builtin", "outside") + PIN, "--yes"]
    else:
        monkeypatch.setattr(sys, "stdin", io.StringIO("y\n" if case == "consented-unpinned" else "n\n"))
        args = [URI]
    rc = add.run_add(args)
    if case == "consented-unpinned":
        assert rc == 0
        assert list(home.rglob("SKILL.md")) == [home / ROOTS[provider] / "swarph-intro/SKILL.md"]
    else:
        assert rc != 0
        assert not any((home / path).exists() for path in ROOTS.values())


def test_named_cell_then_local_precedence(home, monkeypatch):
    monkeypatch.setenv("SWARPH_SELF", "test-cell")
    manifest(home / "swarph/cells/test-cell.yaml", "antigravity")
    assert add.run_add([URI + PIN, "--yes"]) == 0
    assert list(home.rglob("SKILL.md")) == [home / ROOTS["antigravity"] / "swarph-intro/SKILL.md"]
    manifest(home / "cell.yaml", "codex")
    assert add.run_add([URI + PIN, "--yes"]) == 0
    assert (home / ROOTS["codex"] / "swarph-intro/SKILL.md").is_file()
    assert not (home / ROOTS["claude"]).exists()


def test_no_cell_keeps_claude_default(home):
    assert add.run_add([URI, "--yes"]) == 0
    assert list(home.rglob("SKILL.md")) == [home / ROOTS["claude"] / "swarph-intro/SKILL.md"]


@pytest.mark.parametrize("case", ["missing-cell", "unsafe-name", "missing-provider",
                                  "unknown-provider", "malformed-provider", "invalid-cell"])
def test_declared_but_unusable_cell_refuses(home, monkeypatch, case):
    monkeypatch.setenv("SWARPH_SELF", "../bad" if case == "unsafe-name" else "test-cell")
    if case not in ("missing-cell", "unsafe-name"):
        manifest(home / "swarph/cells/test-cell.yaml", "codex")
        (home / "cell.yaml").write_text({
            "missing-provider": "name: test-cell\nrole: test-cell\ncwd: .\n",
            "unknown-provider": "name: test-cell\nrole: test-cell\ncwd: .\nprovider: cursor\n",
            "malformed-provider": "name: test-cell\nrole: test-cell\ncwd: .\nprovider: [codex]\n",
            "invalid-cell": "provider: codex\n",
        }[case], encoding="utf-8")
    assert add.run_add([URI + PIN, "--yes"]) != 0
    assert not any((home / path).exists() for path in ROOTS.values())


def assert_refused_without_writes(home):
    def snapshot():
        return {p.relative_to(home): p.read_bytes() if p.is_file() else None
                for p in home.rglob("*")}

    before = snapshot()
    assert add.run_add([URI + PIN, "--yes"]) == 2
    assert snapshot() == before


@pytest.mark.parametrize("absolute", [False, True], ids=["parent-relative", "absolute"])
def test_self_outside_cells_is_rejected_as_a_name(home, monkeypatch, capsys, absolute):
    monkeypatch.setenv("SWARPH_SELF", str(home / "outside") if absolute else "../outside")
    assert_refused_without_writes(home)
    # A missing-manifest error is also exit 2, but means the invalid name reached lookup.
    assert "invalid SWARPH_SELF" in capsys.readouterr().err


@pytest.mark.parametrize(("role", "cwd"), [("invalid role", "."), ("test-cell", "absent")])
def test_bad_role_or_missing_cwd_refuses(home, role, cwd):
    (home / "cell.yaml").write_text(
        f"name: test-cell\nrole: {role}\ncwd: {cwd}\nprovider: codex\n", encoding="utf-8"
    )
    assert_refused_without_writes(home)


@pytest.mark.parametrize("provider", ["grok", "vibe"])
def test_unsupported_skill_provider_refuses(home, provider):
    manifest(home / "cell.yaml", provider)
    assert_refused_without_writes(home)
