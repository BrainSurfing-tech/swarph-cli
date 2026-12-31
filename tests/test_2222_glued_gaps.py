"""Card #2222. Four small gaps of the secrets filter in glued text, swarph-cli half.

Every secret here is invented at run time; none stands in this file.

Point 1: the command-line layer runs before the assignment layer, so a key
name glued to a `-p` value (``-pPASSWORD=``) is cut together with the password
while the value behind it stays when nothing recognises it without the name.
Point 2: of two glued schemeless addresses the wrong one is cut first.
Point 3: two glued AWS keys stay, even after a second run.
(Point 4 lives in tests/test_2213_open_marker.py.)
"""
from __future__ import annotations

import pytest

from swarph_cli.redact import redact_text_forced as cut

MASK = "[REDACTED:CLI_PASSWORD]"


def _weak(length: int = 35) -> str:
    """Invented weak value: standalone refuses it (no capitals), assignment takes it."""
    alphabet = "abcdefghij0123456789"
    return "".join(alphabet[i % len(alphabet)] for i in range(length))


def _aws_key(body: str) -> str:
    assert len(body) == 16
    return "AKIA" + body


# ── Point 1: a value behind a glued key name ────────────────────────────────

BARE_KEY_SINGLE = [
    # A blank between the glued key name and the value: the command-line
    # layer cuts only `KEY=`, and nothing behind it recognises the value.
    "mysql -pPASSWORD= {v} shop",
    "mysql -pSECRET= {v} shop",
    "sshpass -pPASSWORD= {v} ssh host",
    "sshpass -pSECRET= {v} ssh host",
]


@pytest.mark.parametrize("form", BARE_KEY_SINGLE)
def test_a_value_behind_a_glued_key_name_is_cut_in_one_run(form):
    value = _weak()
    out = cut(form.format(v=value))
    assert value not in out, form
    assert cut(out) == out


TWO_FLAGS = [
    # The key=value layer eats the second flag; the command line must still cut both.
    "mysql --password=PASSWORD= --password {v}",
    "mysqldump --password=PASSWORD= --password {v} shop",
    "docker login --password=PASSWORD= --password {v} hub.example",
    # Card #2222: the `bob:{v}` credential is assembled at runtime so no
    # contiguous scanner-shaped literal sits in this file (curl-auth-user
    # stays active here; no allowlist entry for this file). Byte-identical.
    "curl --user bob:PASSWORD= --user bob:" + "{v} https://host.example/x",
]


@pytest.mark.parametrize("form", TWO_FLAGS)
def test_a_value_behind_a_glued_key_name_and_a_second_flag_is_cut(form):
    value = _weak()
    out = cut(form.format(v=value))
    assert value not in out, form
    assert cut(out) == out


ALREADY_CUT = [
    # No key glued to the flag: the key=value layer cuts the value on its own.
    "mysql --password=PASSWORD= {v} shop",
    "mysqldump --password=PASSWORD= {v} shop",
    "sshpass -p PASSWORD= {v} ssh host",
    "curl -u bob:PASSWORD= {v} https://host.example/x",
    "mysql -p PASSWORD= {v} shop",
    # Attached to the flag with no blank: the whole `KEY=value` goes at once.
    "mysql -pPASSWORD={v} shop",
    "mysql --password=PASSWORD={v} shop",
    # `docker -p` needs `=` or a blank behind it, so the assignment layer
    # still sees `pPASSWORD=` and cuts the value behind it.
    "docker login -pPASSWORD= {v} hub.example",
    "docker login -pSECRET= {v} hub.example",
]


@pytest.mark.parametrize("form", ALREADY_CUT)
def test_a_value_behind_a_free_key_name_stays_cut(form):
    value = _weak()
    out = cut(form.format(v=value))
    assert value not in out, form
    assert cut(out) == out


def test_a_plain_word_behind_a_glued_key_name_stays():
    # `shop` is a database name, not a secret: cutting it would be a false positive.
    assert cut("mysql -pPASSWORD= shop") == "mysql -p" + MASK + " shop"


def test_a_short_flag_behind_a_glued_key_name_is_a_limit():
    """Limit: with two flags where the second is short, the value stays.

    ``mysql -p`` followed by a blank prompts for the password instead of
    taking it, so the command-line layer cannot use the second flag and the
    key=value layer keeps its old behaviour (it eats the bare ``-p``).
    """
    value = _weak()
    text = f"mysql --password=PASSWORD= -p {value}"
    assert value in cut(text)


# ── Point 2: two glued schemeless addresses ──────────────────────────────────

PAIRS = [
    ("bob:{a}@db.example", "bob:{b}@db.example"),
    ("bob:{a}@db.example:5432", "bob:{b}@db.example:5432"),
    ("bob:{a}@localhost", "bob:{b}@localhost"),
    ("bob:{a}@db.example", "bob:{b}@localhost"),
    ("bob:{a}@localhost", "bob:{b}@db.example"),
]


@pytest.mark.parametrize("hosts", PAIRS)
def test_two_glued_addresses_are_both_cut_in_one_run(hosts):
    first, second = "HunterAlpha111", "HunterBeta2222"
    text = hosts[0].format(a=first) + hosts[1].format(b=second)
    out = cut(text)
    assert first not in out, text
    assert second not in out, text
    assert out == hosts[0].format(a="[REDACTED:URI_CREDENTIAL]") + hosts[1].format(b="[REDACTED:URI_CREDENTIAL]")
    assert cut(out) == out


def test_a_single_address_stays_cut():
    out = cut("bob:HunterAlpha111@db.example")
    assert out == "bob:[REDACTED:URI_CREDENTIAL]@db.example"


# ── Point 3: two glued AWS keys ─────────────────────────────────────────────

def test_two_glued_aws_keys_are_both_cut_in_one_run():
    # The boundary character is a letter on purpose: with a digit there the
    # glued-key pass already cuts the second key, with a letter both stay.
    first, second = _aws_key("B2C3D4E5F6G7H8JK"), _aws_key("K1L2M3N4P5Q6R7ST")
    out = cut(first + second)
    assert first not in out
    assert second not in out
    assert out == "[REDACTED:AWS_KEY]" * 2
    assert cut(out) == out


def test_three_glued_aws_keys_are_all_cut_in_one_run():
    keys = (_aws_key("B2C3D4E5F6G7H8JK"), _aws_key("L2M3N4P5Q6R7STUV"), _aws_key("V2W3X4Y5Z6A7BCDE"))
    out = cut("".join(keys))
    for key in keys:
        assert key not in out
    assert out == "[REDACTED:AWS_KEY]" * 3
    assert cut(out) == out


def test_spaced_aws_keys_stay_cut():
    first, second = _aws_key("B2C3D4E5F6G7H8JK"), _aws_key("K1L2M3N4P5Q6R7ST")
    out = cut(first + " " + second)
    assert out == "[REDACTED:AWS_KEY] [REDACTED:AWS_KEY]"
