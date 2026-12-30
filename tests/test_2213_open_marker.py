"""Card #2213. Only a finished marker protects its inside; the sender writes the text.

Every secret here is made at run time; none stands in this file.
"""
from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from pathlib import Path

import pytest

from swarph_cli import redact
from swarph_cli.commands import secret_guard
from swarph_cli.redact import redact_text_forced as cut

OPEN = "[REDACTED:"
SHIELDS = {
    "open": OPEN + " ", "open, known name": "[REDACTED:JWT ", "open, unknown name": "[REDACTED:FOO ",
    "unknown name": "[REDACTED:FOO] ", "two open": OPEN + OPEN + " ", "open custom": "[REDACTED:CUSTOM: ",
    "directly before": OPEN, "line break": "[REDACTED:JWT\n] ", "space": "[REDACTED: JWT] ",
    "lower case": "[redacted:jwt ", "escaped": "\\[REDACTED:JWT\\] ", "finished": "[REDACTED:JWT] ",
    "finished, then open": "[REDACTED:JWT] [REDACTED:JWT ",
}


def _tokens() -> list[str]:
    return [secrets.token_urlsafe(32) for _ in range(2000)]


@pytest.mark.parametrize("shield", SHIELDS)
def test_no_marker_shields_bare_tokens(shield):
    tokens = _tokens()
    out = cut(SHIELDS[shield] + "\n".join(tokens))
    assert sum(t in out for t in tokens) < 20
    assert cut(out) == out


def test_a_token_inside_the_brackets_is_no_class_name():
    for form in ("[REDACTED:{}]", "[REDACTED:CUSTOM:{}]", "[REDACTED:JWT:{}]"):
        tokens = _tokens()
        out = cut("\n".join(form.format(t) for t in tokens))
        assert sum(t in out for t in tokens) < 20


VALUE_RULES = ["password={}", 'api_key: "{}"', "postgres://user:{}@db.example.com/x",
               "user:{}@db.example.com", "mysql -u root -p{}", "mysql --password={}",
               "docker login -p {}", "sshpass -p {}", "curl -u user:{}"]


@pytest.mark.parametrize("rule", VALUE_RULES)
def test_no_marker_shields_a_password(rule):
    word = "Hunter" + secrets.token_hex(2)
    for value in (word, f"[REDACTED{word}", f"[REDACTED:{word}", f"[REDACTED:{word}]",
                  f"[REDACTED:CUSTOM:{word}]", f"[REDACTED:FOO]{word}", f"[REDACTED:JWT{word}", f"[REDACTED:JWT]{word}",
                  f"[REDACTED:JWT][REDACTED:API_KEY]{word}", f"[REDACTED]{word}"):
        if ":" in value and rule.startswith("user:"):
            continue  # a value with a colon was never one for this rule; the scheme rule cuts it
        out = cut(rule.format(value))
        assert word not in out, value
        assert cut(out) == out


@pytest.mark.parametrize("rule", ["{}", *VALUE_RULES])
def test_a_finished_marker_is_not_cut_again(rule):
    names = (*redact.CLASS_NAMES, "CUSTOM:MY_RULE")
    for marker in (*(f"[REDACTED:{name}]" for name in names), "[REDACTED]"):
        for end in ("", ".", ")!", " next"):
            if "@" in rule and end:
                continue
            text = rule.format(marker + end)
            if '"' in rule and end:
                continue
            assert cut(text) == text


@pytest.mark.parametrize("rule", [r for r in VALUE_RULES if not r.startswith("user:")])
def test_no_rest_behind_a_finished_marker_stays(rule):
    word = "Hunter" + secrets.token_hex(2)
    for rest in ("\\" + word, "!\\" + word, "\\n" + word, "\u043f\u0430\u0440\u043e\u043b\u044c",
                 "\u79d8\u5bc6\u79d8\u5bc6", "!!--!!", "!!!!"):
        out = cut(rule.format("[REDACTED:JWT]" + rest))
        assert rest not in out and word not in out
        assert cut(out) == out


@pytest.mark.parametrize("text", ["password=[REDACTED:DSN_CREDENTIAL] ", "curl -u bob:[REDACTED:CLI_PASSWORD] ",
                                  "s://u:[REDACTED:URI_CREDENTIAL]@db.example.com ", "password=[REDACTED] "])
def test_the_prompt_guard_does_not_split_a_marker(text):
    for pad in range(120):
        assert secret_guard._detect_classes("x" * pad + " " + text * 120) == ([], True)
    word = "Hunter" + secrets.token_hex(2)
    assert secret_guard._detect_classes(text * 120 + f"password={word}")[0]


def test_the_prompt_guard_knows_every_class():
    assert set(secret_guard._CLASS_BY_MARKER) - {"CUSTOM"} == set(redact.CLASS_NAMES)


def test_known_limits():
    """Not wanted, only written down: each stays today, with or without a marker."""
    glued = "x" + "gh" + "p_" + "a1B2c3D4e5" * 3
    for text in ("password=[REDACTED:CUSTOM:HUNTER2]", "my_secret=" + "Zk3testQ9vLp7Rw2", glued):
        assert cut(text) == text


def test_an_unknown_class_in_capitals_is_cut():
    """Card #2222, point 4. HUNTER is invented and unknown: no CUSTOM: prefix,
    no entry in CLASS_NAMES, so [REDACTED:HUNTER] is an open marker and shields
    nothing. A fault that treats every [REDACTED:[A-Z]+] as finished (for
    example by folding the class check to upper case) keeps the marker and
    goes red here."""
    for text in ("password=[REDACTED:HUNTER]", 'password="[REDACTED:HUNTER]"',
                 "sshpass -p [REDACTED:HUNTER] x", "mysql -p[REDACTED:HUNTER] x"):
        out = cut(text)
        assert "[REDACTED:HUNTER]" not in out, text
        assert cut(out) == out
    assert cut("password=[REDACTED:HUNTER]") == "password=[REDACTED:DSN_CREDENTIAL]"


def test_the_finished_marker_before_the_rest_is_kept():
    word = "Hunter" + secrets.token_hex(2)
    assert cut(f"password=[REDACTED:JWT]{word} x") == "password=[REDACTED:JWT][REDACTED:DSN_CREDENTIAL] x"
    assert cut(f"sshpass -p [REDACTED:JWT]{word} x") == "sshpass -p [REDACTED:JWT][REDACTED:CLI_PASSWORD] x"


def test_a_long_scheme_keeps_the_marker_and_cuts_the_rest():
    # Runs of 128 characters and more take a path of their own.
    word, scheme = "Hunter" + secrets.token_hex(2), "a.b" * 60
    assert cut(f"{scheme}://user:[REDACTED:JWT]{word}@db.example.com") == (
        f"{scheme}://user:[REDACTED:JWT][REDACTED:URI_CREDENTIAL]@db.example.com")


def test_a_custom_name_is_short_and_in_capitals():
    word = "HUNTER_" + "7" * 25
    for name, stays in ((word, True), (word + "7", False), (word[:-1] + "a", False), ("hunter2", False)):
        for text in (f"password=[REDACTED:CUSTOM:{name}]", f"sshpass -p [REDACTED:CUSTOM:{name}]"):
            assert (cut(text) == text) is stays
            assert (name in cut(text)) is stays


def test_a_long_rule_name_is_cut_to_a_finished_marker():
    out = cut("password=zebra", custom_rules=[("my rule " * 5, "zebra")])
    assert out == "password=[REDACTED:CUSTOM:" + ("MY_RULE_" * 4) + "]"
    assert cut(out) == out


def test_brackets_or_the_word_redacted_do_not_shield_a_login():
    word = "Hunter" + secrets.token_hex(2)
    for text in (f"[user:{word}@db.example.com]", f"REDACTED:{word}@db.example.com",
                 f"CUSTOM:{word}@db.example.com"):
        assert word not in cut(text)


def test_a_known_key_is_not_shielded_by_a_made_up_name():
    github = "gh" + "p_" + secrets.token_hex(15)
    aws = "AK" + "IA" + secrets.token_hex(8).upper()
    for text, key in ((f"[REDACTED:X_{github}]", github), (f"[REDACTED:CUSTOM:X_{aws}]", aws)):
        assert key not in cut(text)


def test_ids_stay():
    ids = [secrets.token_hex(20) for _ in range(1000)] + [str(uuid.uuid4()) for _ in range(1000)]
    for head in ("", OPEN + " "):
        text = head + "\n".join(ids)
        assert cut(text) == text


def test_every_marker_is_built_from_the_one_list():
    source = Path(redact.__file__).read_text(encoding="utf-8")
    code = "\n".join(line.split("#")[0] for line in source.splitlines())
    names = set(re.findall(r"_MARKERS\[['\"](\w+)['\"]\]", code)) | set(re.findall(r"\?P<([A-Z]\w+)>", code))
    assert names - {"XAI_KEY"} == set(redact.CLASS_NAMES)
    # What is left spelled out: the constructor, the custom marker, and the head of _JWT_REST_RE.
    assert set(re.findall(r"\[REDACTED:([A-Z_]+)\\?\]", code)) == {"HIGH_ENTROPY"}


@pytest.mark.parametrize("unit", [OPEN, "[REDACTED:JWT", "[REDACTED:JWT]", "password=" + OPEN,
                                  "[REDACTED:CUSTOM:A", "[REDACTED:CUSTOM:" + "AKI" * 9,
                                  "docker login -p " + OPEN, "sshpass -p " + OPEN])
def test_many_markers_take_under_a_second(unit):
    text = (unit * 200_000)[:200_000]
    start = time.perf_counter()
    cut(text)
    assert time.perf_counter() - start < 1.0


def test_custom_rule_marker_is_a_finished_one(monkeypatch):
    monkeypatch.setenv("SWARPH_REDACT_CUSTOM_RULES", json.dumps([["my rule", "zebra-[0-9]+"]]))
    out = cut("password=zebra-77")
    assert out == "password=[REDACTED:CUSTOM:MY_RULE]"
    monkeypatch.delenv("SWARPH_REDACT_CUSTOM_RULES")
    assert cut(out) == out
