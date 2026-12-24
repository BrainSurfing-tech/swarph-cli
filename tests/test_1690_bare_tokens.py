"""Card #1690: a bare secrets.token_urlsafe(32) value is cut, and ordinary names are not.

The values come from a fixed random seed. Every assertion compares counts, so a
failing test prints no value.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import random
import re
import string
import subprocess
import sys

import pytest

from swarph_cli import redact
from swarph_cli.commands import secret_guard
from swarph_cli.redact import redact_text

MASK = "[REDACTED:HIGH_ENTROPY]"
N = 3000


def _values(size: int = 32, count: int = N) -> list[str]:
    """Same alphabet and length as secrets.token_urlsafe(size)."""
    rng = random.Random(1690)
    return [base64.urlsafe_b64encode(rng.randbytes(size)).rstrip(b"=").decode() for _ in range(count)]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("%s", "%s"),
        ("bad credential %s was sent", "bad credential %s was sent"),
        ('{"detail": "%s", "n": 1}', '{"detail": "%s", "n": 1}'),
        ('{"log": "a\\n%s\\nb"}', '{"log": "a\\%s\\nb"}'),  # the n of the escape is glued to the value
        ("see x%sy here", "see %s here"),
        ("see prefix%ssuffix here", "see %s here"),
        ("see session_token_%s here", "see %s here"),
        ("%s=on", "%s=on"),
    ],
    ids=["alone", "prose", "json", "json-escape", "glued-1", "glued-6", "glued-words", "as-a-name"],
)
def test_nearly_every_bare_value_is_cut_and_the_text_around_it_stays(before, after):
    good = sum(redact_text(before % v) == after % MASK for v in _values())
    assert good >= N * 0.985


@pytest.mark.parametrize(
    "tail",
    [". Next", ".", ".\nNext", '." Next', ".' Next", ".` Next", ".” Next", ".’ Next", ".» Next", ".) Next",
     ".] Next", ".} Next", ".> Next", ".\\nNext", ".\\r\\nNext", '.\\" Next', ".\\' Next", ".\\\\nNext"],
)
def test_a_value_that_ends_a_sentence_is_cut_and_the_full_stop_stays(tail):
    good = sum(redact_text(f"the token is {v}{tail}") == f"the token is {MASK}{tail}" for v in _values())
    assert good >= N * 0.985


@pytest.mark.parametrize("tail", [".json here", ".example.com/x", ".5 here", ".. Next", "./x", ".-x", "._x"])
def test_a_dot_that_does_not_end_a_sentence_is_left_as_it_is(tail):
    assert sum(redact_text(f"see {v}{tail}") != f"see {v}{tail}" for v in _values()) == 0


def test_the_stated_remaining_rate_holds():
    left = sum(redact_text(v) == v for v in _values(count=20_000))
    assert 0 < left < 20_000 * 0.006


@pytest.mark.parametrize(
    "text",
    [
        "TestIPv6WriteMsgUDPAddrPortTargetAddrIPVersion",
        "TestOneMoreLongNameThatHasManyShortWordsInsideOfItsCamelCase",
        "Llama-3-2-11B-Vision-Instruct-Q4_K_M-GGUF-v1-2",
        "Card-1690-Bare-Tokens-Release-2026-12-23-Notes-V2",
        "PR70-28f3aef-7fd934d-100e098-4d378c8-90055cc",
        "Session_0b1e211a-4e73-4831-943e-9123ae133320_Log",
        "Branch-Fce1A865caee86179F11B7d3a63bd2edB48e2dce-v2-Of-The-Fix",
        "sha256:1b8m03r63zqhnjf7l5wnldhh7c134ap5vpj0850ymkq1iyzicy5s",
        "_ZNKSbIwSt11char_traitsIwESaIwEE7compareERKS2_",
        "/home/ubuntu/ProjectAlpha/Report2026/swarph_cli/Notes",
        "https://h.example.com/Docs/Project-Alpha-2026-Q4-Report-7B-Final-2-V3?tab=2",
    ],
)
def test_long_names_ids_and_paths_are_kept(text):
    for tail in (" here", ". Next", ".", '."', ".)"):
        assert redact_text(f"see {text}{tail}") == f"see {text}{tail}"


@pytest.mark.parametrize("tail", ["", ".", ". Next", '."', " x"])
@pytest.mark.parametrize(
    ("size", "line"),
    [(32, "%s="), (32, "h1:%s="), (32, "SHA256:%s"), (32, "sha256-%s="), (48, "%s"), (57, "%s")],
    ids=["padded-sha256", "go-sum", "ssh-fingerprint", "sri", "base64-line-64", "base64-line-76"],
)
def test_base64_checksums_and_data_that_were_kept_are_still_kept(size, line, tail, monkeypatch):
    values = (v.replace("-", "+").replace("_", "/") for v in _values(size, 4_000))
    texts = [line % v + tail for v in values]
    with monkeypatch.context() as without_the_new_check:
        without_the_new_check.setattr(redact, "_holds_urlsafe_token", lambda run: False)
        kept_before = [t for t in texts if redact_text(t) == t]
    assert kept_before
    assert sum(redact_text(t) != t for t in kept_before) == 0


@pytest.mark.parametrize(
    ("size", "line"),
    [(32, "SHA256:%s."), (32, "key is SHA256:%s. Next"), (48, "%s."), (57, "%s. Next")],
    ids=["ssh-fingerprint", "ssh-fingerprint-prose", "base64-line-64", "base64-line-76"],
)
def test_the_older_check_does_not_start_to_cut_before_a_full_stop(size, line):
    values = (v.replace("-", "+").replace("_", "/") for v in _values(size, 10_000))
    assert sum(redact_text(line % v) != line % v for v in values) == 0


@pytest.mark.parametrize("tail", ["]", ".]", ". x]"])
def test_a_value_inside_an_existing_marker_is_left_alone(tail):
    assert sum(redact_text(f"[REDACTED:CUSTOM:{v}{tail}") != f"[REDACTED:CUSTOM:{v}{tail}" for v in _values()) == 0


# Invented keys whose whole run, with an id prefix in front, is 43 to 63 characters long.
_ALNUM = string.ascii_letters + string.digits
_KEYS = {
    "anthropic": ("Anthropic", "sk-" + "ant-api03-", 43, _ALNUM + "-_"),
    "anthropic-oauth": ("Anthropic", "sk-" + "ant-oat01-", 40, _ALNUM + "-_"),
    "github": ("GitHub", "github" + "_pat_", 40, _ALNUM),
    "openai": ("API key", "sk-" + "proj-", 43, _ALNUM + "-_"),
    "openai-service": ("API key", "sk-" + "svcacct-", 40, _ALNUM + "-_"),
    "slack": ("Slack", "xox" + "b-123456789012-", 24, _ALNUM),
    "google": ("GCP (Google Cloud)", "AI" + "za", 35, _ALNUM + "-_"),
    "xai": ("API key", "x" + "ai-", 43, _ALNUM + "-_"),
    "aws": ("AWS", "AK" + "IA" + "Q7" * 8 + "-", 25, _ALNUM + "-_"),
}


def _keys(name: str, count: int = 100) -> list[str]:
    rng = random.Random(name)
    _, prefix, size, alphabet = _KEYS[name]
    return [prefix + "".join(rng.choices(alphabet, k=size)) for _ in range(count)]


def _hook(prompt: str, capsys) -> str:
    """The reason of a block, or "" for a prompt that is let through without a word."""
    assert secret_guard.run_hook(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": prompt})) == 0
    out = capsys.readouterr()
    assert out.err == ""
    if not out.out:
        return ""
    reply = json.loads(out.out)
    assert reply["decision"] == "block"
    return reply["reason"]


@pytest.mark.parametrize("name", ["anthropic", "anthropic-oauth", "github", "openai", "openai-service", "slack"])
@pytest.mark.parametrize("id_prefix", ["req_", "msg_", "toolu_"])
def test_the_prompt_guard_blocks_a_known_key_right_after_an_id_prefix(id_prefix, name, capsys):
    label = _KEYS[name][0]
    for tail in (" please", "."):
        assert sum(label in _hook(f"look at {id_prefix}{key}{tail}", capsys) for key in _keys(name)) == 100


@pytest.mark.parametrize("id_prefix", ["req_", "msg_", "toolu_"])
def test_the_prompt_guard_still_lets_ordinary_ids_through(id_prefix, capsys):
    rng = random.Random(1690)
    ids = [id_prefix + "".join(rng.choices(_ALNUM, k=size)) for size in (24, 43) for _ in range(100)]
    assert sum(redact_text(i) == MASK for i in ids[100:]) > 95  # the redactor does cut the long ones
    assert sum(_hook(f"look at {i} please", capsys) != "" for i in ids) == 0


@pytest.mark.parametrize("name", _KEYS)
def test_the_url_safe_check_never_takes_the_class_of_a_known_key(name, monkeypatch):
    texts = [f"a {lead}{key}{tail}" for key in _keys(name) for lead in ("", "req_", "field", "7", "\\n") for tail in ("", ".", "-x y")]
    texts += [f"{v} {t}" for v, t in zip(_values(count=len(texts)), texts)]

    def known(text: str) -> list[str]:
        return [m for m in re.findall(r"\[REDACTED:[A-Z_]+\]", redact_text(text)) if m != MASK]

    now = [known(t) for t in texts]
    monkeypatch.setattr(redact, "_holds_urlsafe_token", lambda run: False)
    before = [known(t) for t in texts]
    assert sum(map(len, before)) > 0
    assert sum(a != b for a, b in zip(before, now)) == 0


def test_one_megabyte_runs_do_not_hang():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from swarph_cli.redact import redact_text\n"
            "for unit in ('a', '-', '.', 'aB', 'aB3', 'aB3-_', 'aB3.', 'a' * 62 + 'B ', 'a' * 62 + 'B. ', 'aB3' * 20 + '.' + '\\\\' * 999):\n"
            "    redact_text(unit * (1_000_000 // len(unit)))",
        ],
        cwd=Path(__file__).resolve().parents[1] / "src",
        timeout=30,
        check=True,
    )
