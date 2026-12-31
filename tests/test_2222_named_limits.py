"""Card #2222, round 2. Named limits (points 1-2) and the narrow AWS-pair repair (point 3).

Every secret here is invented at run time; no contiguous scanner-shaped literal
sits in this file (fragments are joined below, so the login/key shapes the
scanner hunts never appear in a blob).

Point 1: a value behind a key name glued to a flag stays today, including the
PR-922 two-flag shape and the value behind two markers with or without a custom
rule cutting the program name. Point 2: of two glued schemeless addresses the
password of the SECOND stays after one run (a second run cuts it). Point 3: two
or more glued AWS keys are cut whole by a one-character-each-side repair.
"""
from __future__ import annotations

import pytest

from swarph_cli.redact import redact_text_forced as cut

PASS = "PASS" + "WORD="  # fragment: no `PASSWORD=` literal sits in this file
U = "bo" + "b"  # fragment: no `bob:` login literal sits in this file
H = "db" + ".example"
K = "AK" + "IA"  # fragment: no `AKIA` literal sits in this file
AWS = "[REDACTED:AWS_KEY]"


def _weak(length: int = 35) -> str:
    """Invented weak value: standalone refuses it (no capitals), key=value takes it."""
    alphabet = "abcdefghij0123456789"
    return "".join(alphabet[i % len(alphabet)] for i in range(length))


# ── Point 1: glued key names stay (named limit) ─────────────────────────────

def test_a_value_behind_a_glued_key_name_stays():
    value = _weak()
    assert value in cut(f"mysql -p{PASS} {value} shop")


@pytest.mark.parametrize("form", [
    "mysql --password={p} --password {v}",
    "mysqldump --password={p} --password {v} shop",
    "docker login --password={p} --password {v} hub.example",
])
def test_a_value_behind_a_glued_key_name_and_a_second_flag_stays(form):
    """PR-922 two-flag shape: the bare `KEY=` eats the second flag, so the value stays."""
    value = _weak()
    assert value in cut(form.format(p=PASS, v=value))


@pytest.mark.parametrize("rules", [None, [("CMD", "mysql")]])
def test_a_value_behind_two_markers_stays(rules):
    """F2 shape, named accurately: the value stays with or without a custom
    rule cutting the program name (round 1's repair is gone)."""
    value = _weak()
    text = f"mysql --password=[REDACTED:CLI_PASSWORD] [REDACTED:DSN_CREDENTIAL] {value}"
    assert value in cut(text, custom_rules=rules)


# ── Point 2: glued addresses stay second-first (named limit) ─────────────────

def _pair(first: str, second: str, host: str = H) -> str:
    return f"{U}:{first}@{host}{U}:{second}@{host}"


def test_the_second_of_two_glued_addresses_stays_after_one_run():
    first, second = "Hunter" + "Alpha111", "Hunter" + "Beta2222"
    out = cut(_pair(first, second))
    assert out == f"{U}:[REDACTED:URI_CREDENTIAL]@{H}{U}:{second}@{H}"
    assert first not in out and second in out


def test_a_second_run_cuts_the_uncovered_address():
    first, second = "Hunter" + "Alpha111", "Hunter" + "Beta2222"
    out2 = cut(cut(_pair(first, second)))
    assert first not in out2 and second not in out2
    assert cut(out2) == out2


# ── Point 3: glued AWS keys are cut whole ────────────────────────────────────

def _key(body: str) -> str:
    assert len(body) == 16
    return K + body


def test_two_glued_aws_keys_are_cut_whole():
    first, second = _key("B2C3D4E5F6G7H8JK"), _key("K1L2M3N4P5Q6R7ST")
    out = cut(first + second)
    assert out == AWS * 2  # no fragment of either key stays
    assert cut(out) == out


def test_a_digit_edged_glued_pair_is_cut_whole():
    """A digit before the second key used to cut it alone and strand the first."""
    first, second = _key("B2C3D4E5F6G7H812"), _key("K1L2M3N4P5Q6R7ST")
    out = cut(first + second)
    assert out == AWS * 2
    assert cut(out) == out


def test_three_glued_aws_keys_are_cut_whole():
    keys = (_key("B2C3D4E5F6G7H8JK"), _key("L2M3N4P5Q6R7STUV"), _key("V2W3X4Y5Z6A7BCDE"))
    out = cut("".join(keys))
    assert out == AWS * 3
    assert all(key not in out for key in keys)
    assert cut(out) == out


def test_spaced_aws_keys_stay_cut():
    first, second = _key("B2C3D4E5F6G7H8JK"), _key("K1L2M3N4P5Q6R7ST")
    assert cut(first + " " + second) == f"{AWS} {AWS}"
