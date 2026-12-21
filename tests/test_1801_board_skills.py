"""Card #1801 P1 step 2 (contract msg:123268): four board skills in the wheel, served by the
read-only swarph_skill_list / swarph_skill_get MCP tools and installable with `swarph add`."""
from __future__ import annotations

import asyncio
import builtins
import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from swarph_cli import skills_catalog as K
from swarph_cli.commands import add as add_cmd
from swarph_cli.commands import mcp_server

ROOT = Path(__file__).resolve().parents[1]
BOARD = ("board-close-formats", "board-writing-an-accept", "board-review-protocol", "durable-first")
needs_sdk = pytest.mark.skipif(mcp_server.mcp is None, reason="optional MCP SDK not installed")


def test_the_exposed_set_is_exactly_the_four_board_skills():
    assert K.BOARD_SKILLS == BOARD
    assert [e["name"] for e in K.list_skills()] == list(BOARD)
    assert K.get_skill("i-have-adhd")["error"] == "unknown skill"  # packaged, but not exposed


@pytest.mark.parametrize("name", BOARD)
def test_each_skill_meets_the_byte_and_frontmatter_contract(name):
    raw = (ROOT / "src/swarph_cli/skills" / name / "SKILL.md").read_bytes()
    rec = K.get_skill(name)
    assert rec["frontmatter"] == {"name": name, "description": rec["description"]}
    assert rec["description"] and len(raw) <= 100_000
    assert rec["size"] == len(raw)
    assert rec["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert rec["text"] == raw.decode("utf-8")  # verbatim
    assert rec["uri"] == f"skill://{name}/SKILL.md"
    entry = next(e for e in K.list_skills() if e["name"] == name)
    assert entry == {k: rec[k] for k in ("name", "description", "uri", "digest", "size")}


@pytest.mark.parametrize("name", ["", "../x", "board-close-formats/../durable-first", "BOARD-CLOSE-FORMATS",
                                  None, 3, ["durable-first"]])
def test_an_unknown_or_traversal_name_is_an_error_listing_the_known_skills(name):
    rec = K.get_skill(name)
    assert set(rec) == {"error", "name", "known"}  # the agreed error shape (#9164)
    assert rec["error"] == "unknown skill" and rec["known"] == list(BOARD)
    assert rec["name"] == str(name)[:80]


def test_the_error_echo_is_bounded():
    assert K.get_skill("x" * 500)["name"] == "x" * 80


@pytest.mark.parametrize("name, needles", [
    ("board-close-formats", ["only on a **PASS** close", "same card and the same step",
                             "on this card's thread and you posted it", "built-head=<40-hex>",
                             "validated-head=<40-hex>", "`Relationship: not-author`",
                             "`Relationship: co-author`", "must be exactly `PASS` or `FAIL`",
                             "starting at the beginning of its own line", "--outcome superseded --replacement-row"]),
    ("board-review-protocol", ["Only if that close is a PASS can it carry `--supersedes <old id>`", "A finding blocks only if"]),
])
def test_the_skill_texts_state_the_gateway_rules_reviewers_pinned(name, needles):
    # plan-review #9164 (gpt-lc) checked these against mesh-gateway main 74d7c5a:
    # --supersedes is refused on a non-pass close (server.py "supersedes requires outcome pass"),
    # and a msg:<id> ref must be on the card's thread and posted by the closer.
    text = K.get_skill(name)["text"]
    for needle in needles:
        assert needle in text


def _skill(root, name, body: bytes):
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


@pytest.mark.parametrize("body, error", [
    (b"no frontmatter\n", "frontmatter"),
    (b"---\nname: durable-first\n---\n", "frontmatter"),
    (b"---\nname: durable-first\ndescription: d\nlicense: MIT\n---\n", "frontmatter"),
    (b"---\nname: board-close-formats\ndescription: d\n---\n", "frontmatter"),  # names another skill
    (b"---\nname: durable-first\ndescription: d\n", "frontmatter"),  # never closed
    (b"---\nname: durable-first\ndescription: \xff\n---\n", "not UTF-8"),
    (b"---\nname: durable-first\ndescription: d\n---\n" + b"x" * 100_000, "larger than"),
], ids=["no-frontmatter", "no-description", "extra-key", "other-name", "unclosed", "not-utf8",
        "oversize"])  # #2047: a 100 KB param id overflows Windows' 32767-char PYTEST_CURRENT_TEST
def test_a_malformed_skill_file_is_an_error_not_a_record(tmp_path, monkeypatch, body, error):
    monkeypatch.setattr(K, "_DIR", tmp_path)
    _skill(tmp_path, "durable-first", body)
    rec = K.get_skill("durable-first")
    assert error in rec["error"] and "text" not in rec
    assert next(e for e in K.list_skills() if e["name"] == "durable-first")["error"] == rec["error"]


def test_a_missing_or_unreadable_file_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "_DIR", tmp_path)
    assert K.get_skill("durable-first")["error"] == "unreadable: FileNotFoundError"
    (tmp_path / "durable-first" / "SKILL.md").mkdir(parents=True)
    assert K.get_skill("durable-first")["error"].startswith("unreadable: ")


def test_crlf_frontmatter_parses_and_the_bytes_stay_verbatim(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "_DIR", tmp_path)
    raw = b"---\r\nname: durable-first\r\ndescription: d\r\n---\r\nbody\r\n"
    _skill(tmp_path, "durable-first", raw)
    rec = K.get_skill("durable-first")
    assert rec["text"] == raw.decode() and rec["size"] == len(raw)


def _forbid_side_effects(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a skill handler reached for the network, a subprocess or an install")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(add_cmd, "_install_skill_files", refuse)
    real_open = builtins.open

    def read_only_open(file, mode="r", *a, **k):
        if any(c in mode for c in "wax+"):
            raise AssertionError(f"a skill handler opened {file!r} for writing")
        return real_open(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", read_only_open)


@pytest.fixture
def no_side_effects(monkeypatch):
    _forbid_side_effects(monkeypatch)


def test_the_catalog_is_local_and_read_only(no_side_effects):
    assert len(K.list_skills()) == 4
    assert K.get_skill("durable-first")["text"].startswith("---")


@needs_sdk
def test_the_mcp_tools_are_registered_and_serve_the_catalog():
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"swarph_skill_list", "swarph_skill_get"} <= set(tools)
    assert "not the MCP Skills extension" in tools["swarph_skill_list"].description
    assert "installs nothing" in tools["swarph_skill_get"].description


@needs_sdk
def test_the_mcp_tools_are_local_and_read_only(monkeypatch):
    loop = asyncio.new_event_loop()  # the loop's own self-pipe socket is made before the guard
    try:
        _forbid_side_effects(monkeypatch)
        listed = loop.run_until_complete(mcp_server.mcp.call_tool("swarph_skill_list", {}))
        got = loop.run_until_complete(mcp_server.mcp.call_tool("swarph_skill_get", {"name": "board-close-formats"}))
    finally:
        monkeypatch.undo()
        loop.close()
    assert "board-review-protocol" in str(listed)
    assert "built-head=<40-hex>" in str(got)


def test_swarph_add_knows_the_four_and_their_descriptions_match_the_frontmatter():
    for name in BOARD:
        description, files = add_cmd._PACKAGED_SKILLS[name]
        assert files == ("SKILL.md",)
        assert description == K.get_skill(name)["description"]
        bundle = add_cmd.resolve_builtin_skill(name)
        # swarph add reads text mode; the catalog keeps raw bytes, so a CRLF checkout differs
        # only in newlines (#2047, scheduled Windows CI 12-13).
        assert dict(bundle.files)["SKILL.md"] == K.get_skill(name)["text"].replace("\r\n", "\n")


def test_the_installed_wheel_serves_the_skills(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    dist, target = tmp_path / "dist", tmp_path / "site"
    built = subprocess.run([sys.executable, "-m", "pip", "wheel", ".", "--no-deps", "-w", str(dist)],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
    assert built.returncode == 0, built.stderr[-2000:]
    wheel, = dist.glob("swarph_cli-*.whl")
    installed = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--no-index",
                                "--target", str(target), str(wheel)],
                               env=env, capture_output=True, text=True, timeout=600)
    assert installed.returncode == 0, installed.stderr[-2000:]
    probe = ("import json, sys; sys.path.insert(0, sys.argv[1]); from swarph_cli import skills_catalog as K; "
             "print(json.dumps([K.__file__, K.list_skills(), K.get_skill('durable-first')['size']]))")
    ran = subprocess.run([sys.executable, "-I", "-c", probe, str(target)], cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr[-2000:]
    where, listed, size = json.loads(ran.stdout)
    assert where.startswith(str(target))  # the installed copy, not the tree
    assert [e["name"] for e in listed] == list(BOARD) and not any("error" in e for e in listed)
    assert size == (ROOT / "src/swarph_cli/skills/durable-first/SKILL.md").stat().st_size
