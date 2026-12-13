"""The board skills shipped in the swarph-cli wheel, read for the swarph_skill_list and
swarph_skill_get MCP tools (card #1801 P1 step 2, contract msg:123268).

Read-only and local: standard library only, no network, no subprocess, no install, no
writes. The ``skill://`` URIs are identifiers only. These are flat swarph tools, not the
MCP Skills extension's wire methods, and the URIs are not served through resources/read.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional

#: The only names these tools expose. Other packaged skills (i-have-adhd) stay out.
BOARD_SKILLS = ("board-close-formats", "board-writing-an-accept", "board-review-protocol",
                "durable-first")
_DIR = Path(__file__).resolve().parent / "skills"
_MAX_BYTES = 100_000  # Claude Code's per-file limit for skills from MCP servers
_FIELDS = ("name", "description")  # the closed v1 frontmatter


def _frontmatter(text: str) -> Optional[dict]:
    """``{name, description}`` from the leading ``---`` block, or None when the block is
    missing, malformed, or has any other key."""
    lines = text.split("\n")
    if not lines or lines[0].rstrip("\r") != "---":
        return None
    fields = {}
    for line in lines[1:]:
        line = line.rstrip("\r")
        if line == "---":
            break
        key, sep, value = line.partition(": ")
        if not sep or key not in _FIELDS or key in fields or not value.strip():
            return None
        fields[key] = value.strip()
    else:
        return None
    return fields if set(fields) == set(_FIELDS) else None


def _unknown(name) -> dict:
    return {"error": "unknown skill", "name": str(name)[:80], "known": list(BOARD_SKILLS)}


def _load(name: str) -> dict:
    """The full record for a known name, or an error dict. One bounded raw read feeds
    size, digest and text, so the three always describe the same bytes."""
    path = _DIR / name / "SKILL.md"
    try:
        with open(path, "rb") as f:
            raw = f.read(_MAX_BYTES + 1)
    except OSError as exc:
        return {"error": f"unreadable: {type(exc).__name__}", "name": name}
    if len(raw) > _MAX_BYTES:
        return {"error": f"larger than {_MAX_BYTES} bytes", "name": name}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"error": "not UTF-8", "name": name}
    fm = _frontmatter(text)
    if fm is None or fm["name"] != name:
        return {"error": "frontmatter is not exactly name and description, or names another skill",
                "name": name}
    return {"name": name, "description": fm["description"], "uri": f"skill://{name}/SKILL.md",
            "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw),
            "frontmatter": fm, "text": text}


def list_skills() -> list[dict]:
    """One entry per board skill: name, description, uri, digest, size; or name and error."""
    out = []
    for name in BOARD_SKILLS:
        rec = _load(name)
        out.append(rec if "error" in rec else {k: rec[k] for k in ("name", "description", "uri",
                                                                     "digest", "size")})
    return out


def get_skill(name) -> dict:
    """The list entry plus frontmatter and the verbatim text. An unknown name is
    {error: "unknown skill", name: <the input as str, at most 80 characters>, known: [...]};
    the name only echoes what was refused. The name is matched against BOARD_SKILLS and never
    used to build a path."""
    if not isinstance(name, str) or name not in BOARD_SKILLS:
        return _unknown(name)
    return _load(name)
