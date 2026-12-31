"""Card #2222, round 3. Three named limits, each pinned to TODAY's behaviour.

Every secret here is invented at run time; no contiguous scanner-shaped literal
sits in this file (fragments are joined below, so the login/key shapes the
scanner hunts never appear in a blob).

Point 1: a value behind a key name glued to a flag stays today, including the
PR-922 two-flag shape and the value behind two markers with or without a custom
rule cutting the program name. Point 2: of two glued schemeless addresses the
password of the SECOND stays after one run (a second run cuts it). Point 3
(round 3 decision, the repair goes out): two glued AWS keys stand as today -
no pair cut - because cutting the pair changes the right-context the
neighbouring urlsafe layer sees, which can un-mask a value main hides. The
47-character neighbouring-value case below stays hidden in both contexts.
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


# ── Point 3: glued AWS keys stand (named limit, no repair) ───────────────────

def _key(body: str) -> str:
    assert len(body) == 16
    return K + body


def test_two_glued_aws_keys_stand_as_today():
    """Round 3: the pair stands - re-adding any pair cut turns this red."""
    first, second = _key("B2C3D4E5F6G7H8JK"), _key("K1L2M3N4P5Q6R7ST")
    assert cut(first + second) == first + second


def test_three_glued_aws_keys_stand_as_today():
    keys = (_key("B2C3D4E5F6G7H8JK"), _key("L2M3N4P5Q6R7STUV"), _key("V2W3X4Y5Z6A7BCDE"))
    text = "".join(keys)
    assert cut(text) == text


def test_spaced_aws_keys_stay_cut():
    first, second = _key("B2C3D4E5F6G7H8JK"), _key("K1L2M3N4P5Q6R7ST")
    assert cut(first + " " + second) == f"{AWS} {AWS}"


@pytest.mark.parametrize("prefix", ["", "user6@example.com:"])
def test_a_glued_pair_does_not_unmask_a_neighbouring_value(prefix):
    """Sec-daybreak's 47-character shape stays hidden in both contexts: cutting
    the pair changes the right-context the neighbouring urlsafe layer sees,
    which un-masks this value, so there is no pair cut. Invented values only."""
    value = '6AzsDx5nLHH_' + 'hmb5H_UVCSeyY5jb30fk6OxsM8lacOMf-8T'
    assert len(value) == 47
    pair = ('AK' + 'IA' + 'QPHZJQGW9VLOVWVJ') + ('AK' + 'IA' + '01UYA4EOIRFTD25X')
    assert value not in cut(prefix + value + '=' + pair)
