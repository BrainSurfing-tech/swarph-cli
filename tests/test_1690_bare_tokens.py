"""Card #1690: a bare secrets.token_urlsafe(32) value is cut, and ordinary names are not.

The values come from a fixed random seed. Every assertion compares counts, so a
failing test prints no value.
"""
from __future__ import annotations

import base64
from collections import Counter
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
def test_a_value_inside_a_made_up_marker_is_cut(tail):
    # Until card #2213 it was left alone: the sender could shield it.
    values = list(_values())
    assert sum(v in redact_text(f"[REDACTED:CUSTOM:{v}{tail}") for v in values) < len(values) / 100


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


# A second key glued behind a first one, in the ways the passes of main find it.
_SECOND = {
    "GITHUB_TOKEN": [("0", "gh" + "p_" + "m" * 36), ("_", "github" + "_pat_" + "m" * 40)],
    "GCP_API_KEY": [("0", "AI" + "za" + "m" * 35), ("_", "AI" + "za" + "m" * 35)],
    "AWS_KEY": [("0", "AK" + "IA" + "M" * 16), ("_", "AS" + "IA" + "M" * 16)],
    "API_KEY": [("-", "sk-" + "proj-" + "m" * 20), ("-", "x" + "ai-" + "m" * 20)],
    "SLACK_TOKEN": [("-", "xox" + "b-" + "m" * 20)],
    "JWT": [("-", "ey" + "J" + "m" * 9 + ".ey" + "J" + "m" * 9 + "." + "m" * 9)],
}


@pytest.mark.parametrize("marker", _SECOND)
@pytest.mark.parametrize("form", ["api01", "api02", "oat01", "ort01", "apst01", "sid02", "admin02"])
def test_a_new_form_never_swallows_the_key_glued_behind_it(form, marker, capsys):
    label = secret_guard._CLASS_BY_MARKER[marker]
    for joint, second in _SECOND[marker]:
        for edge in ("-é", "-я", "-中", "-ß", "-é."):
            text = f"look at fieldsk-ant-{form}-" + "m" * 12 + joint + second + edge
            left = edge if joint != "-" else edge[1:]  # these keys may hold a "-" and take it along
            assert redact_text(text) == f"look at field[REDACTED:ANTHROPIC_KEY][REDACTED:{marker}]{left}"
            assert label in _hook(text, capsys)


def test_a_key_inside_a_jwt_shape_keeps_its_class():
    text = "log\\ney" + "J" + "m" * 9 + ".ey" + "J" + "m" * 9 + "7gh" + "p_" + "m" * 36
    assert redact_text(text) == "log\\n[REDACTED:JWT][REDACTED:GITHUB_TOKEN]"


def _glued_texts(count: int) -> list[str]:
    """Invented keys glued to each other, to words, ids and letters outside ASCII."""
    rng = random.Random(10322)
    url_safe = _ALNUM + "-_"

    def body(alphabet: str, low: int, high: int) -> str:
        size = rng.randint(low, high)
        return rng.choice("mQ7") * size if rng.random() < 0.3 else "".join(rng.choices(alphabet, k=size))

    def key() -> str:
        return rng.choice([
            lambda: "sk-ant-" + rng.choice(["api01-", "api03-", "oat01-", "ort01-", "sid02-", ""]) + body(url_safe, 6, 60),
            lambda: "sk-ant-" + rng.choice(["api02-", "apst01-", "admin02-"]) + body(url_safe, 6, 60),
            lambda: rng.choice(["gh" + "p_", "github" + "_pat_"]) + body(_ALNUM, 18, 40),
            lambda: rng.choice(["sk-", "sk-" + "proj-", "x" + "ai-"]) + body(url_safe, 14, 50),
            lambda: "AI" + "za" + body(url_safe, 34, 36),
            lambda: "xox" + "b-" + body(_ALNUM + "-", 7, 40),
            lambda: "AK" + "IA" + body(string.ascii_uppercase, 16, 16),
            lambda: "ey" + "J" + body(url_safe, 4, 30) + ".ey" + "J" + body(url_safe, 4, 60),
            lambda: "password=" + body(url_safe, 6, 50),
            lambda: body(url_safe, 30, 64),
        ])()

    texts = []
    for _ in range(count):
        text = "look at " + rng.choice(["", "field", "req_", "msg_", "toolu_", "7", "_", "é", "\\n", "-", "/", "key="]) + key()
        for _ in range(rng.choice([0, 1, 1, 2])):
            text += rng.choice(["", "0", "_", "-", "x", "é", ".", "=", "\\n", " "]) + key()
        texts.append(text + rng.choice(["-é", "é", "_é", "-я", "-中", "ß", "-é.", "", "-", ".", '."', "=", "/x", ".json"]) + " merci")
    return texts


def _blocked_before(prompt: str) -> bool:
    """The guard's rule before card #1690, for a prompt of one chunk: an id is dropped or it stays.

    Call it with the added passes switched off, then it decides like the two old files.
    """
    def strip(m: re.Match) -> str:
        return "ID" if classes_of(m.group(0)) in ([], ["high-entropy secret"]) else m.group(0)

    classes_of = secret_guard._classes_of
    return bool(classes_of(prompt)) and bool(classes_of(secret_guard._ID_SHAPE_RE.sub(strip, prompt)))


@pytest.mark.parametrize("edge", ["é", "я", "中", "ß"])
@pytest.mark.parametrize("form", ["api01", "api02", "oat01", "ort01", "apst01", "sid02", "admin02"])
def test_the_prompt_guard_blocks_a_key_in_an_id_next_to_an_ordinary_id(form, edge, capsys):
    rng = random.Random(form)
    for id_prefix in ("req_", "msg_", "toolu_"):
        ordinary = id_prefix
        while redact_text(ordinary) != MASK:  # an id that the redactor cuts, as it does most of them
            ordinary = id_prefix + "".join(rng.choices(_ALNUM, k=36))
        keyed = f"{id_prefix}fieldsk-ant-{form}-" + "m" * 12 + "-" + "".join(rng.choices(_ALNUM, k=36)) + edge
        assert _hook(f"voici {ordinary} merci", capsys) == ""
        for prompt in (f"voici {ordinary} et {keyed} merci", f"voici {keyed} et {ordinary} merci"):
            assert "Anthropic" in _hook(prompt, capsys)


def test_no_prompt_with_several_ids_passes_that_was_blocked_before(monkeypatch, capsys):
    rng = random.Random(10341)
    url_safe = _ALNUM + "-_"

    def text(alphabet: str, low: int, high: int) -> str:
        return "".join(rng.choices(alphabet, k=rng.randint(low, high)))

    def one_id() -> str:
        prefix = rng.choice(["req_", "msg_", "toolu_"])
        if rng.random() < 0.45:
            return prefix + text(_ALNUM, 24, 57)
        lead = rng.choice(["field", "x", "word_", "", "7"])
        if rng.random() < 0.25:
            name = rng.choice(list(_KEYS))
            return prefix + lead + _keys(name, 9)[rng.randrange(9)] + rng.choice(["é", "-é", "я", "", "."])
        form = rng.choice(["api01-", "api02-", "oat01-", "ort01-", "apst01-", "sid02-", "api03-", ""])
        return prefix + lead + "sk-ant-" + form + text(url_safe, 8, 40) + "-" + text(_ALNUM, 20, 57) + rng.choice(["é", "я", "中", "ß", "", "."])

    prompts = ["voici " + " et ".join(one_id() for _ in range(rng.choice([2, 2, 3]))) + " merci" for _ in range(3_000)]
    now = [bool(_hook(p, capsys)) for p in prompts]
    monkeypatch.setattr(redact, "_apply_added_passes", lambda text: text)
    before = [_blocked_before(p) for p in prompts]
    assert sum(before) > 1_000
    assert sum(b and not n for b, n in zip(before, now)) == 0


def test_the_added_passes_only_add(monkeypatch, capsys):
    """What the passes of main cut stays cut, with its class, in the text and in the prompt guard."""
    texts = _glued_texts(8_000)

    def markers(text: str) -> Counter:
        return Counter(re.findall(r"\[REDACTED:[A-Z_]+", text))

    def shown(text: str) -> str:
        return re.sub(r"\[REDACTED:[^\]]*\]", "", text)

    def only_drops_characters(before: str, after: str) -> bool:
        rest = iter(before)
        return all(ch in rest for ch in after)

    now = [redact_text(t) for t in texts]
    blocked_now = [bool(_hook(t, capsys)) for t in texts[:2_000]]
    monkeypatch.setattr(redact, "_apply_added_passes", lambda text: text)
    main = [redact_text(t) for t in texts]
    blocked_main = [_blocked_before(t) for t in texts[:2_000]]

    assert sum(a != t for a, t in zip(main, texts)) > 4_000 and sum(a != b for a, b in zip(main, now)) > 400
    assert sum(bool(markers(a) - markers(b)) for a, b in zip(main, now)) == 0
    assert sum(not only_drops_characters(shown(a), shown(b)) for a, b in zip(main, now)) == 0
    assert sum(blocked_main) > 1_000
    assert sum(a and not b for a, b in zip(blocked_main, blocked_now)) == 0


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
