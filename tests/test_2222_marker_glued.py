"""Card #2222, follow-up. Text glued directly behind a marker is cleaned on merits.

Every secret here is invented for the test; none is real.

A finished marker ends at ``]``; whatever stands behind it is ordinary text
again (card #2213: an open marker never shields what stands behind it). Each
layer must therefore cut what it would cut anywhere else: a URI credential,
a glued flag value, a key=value pair, a bare high-entropy run. Innocent
prose behind a marker stands. Two new-layer faults drove this file:

- the glued schemeless-address pair pass used the inside of a marker
  (``REDACTED:``) as the first user, so one marker plus address soup became
  a single swallowed ``[REDACTED:DSN_CREDENTIAL]``;
- the same pass spanned ``;``/``,``/``|`` separators, deleting the
  separators so the key=value layer swallowed the tail.

Both are fixed by refusing a pair whose first user starts a marker or sits
inside a finished one. Three glued addresses still need a second run (pinned
limit from the pair pass); ``mysql -p`` with a blank still prompts (pinned
limit from the glued-key pass).
"""
from __future__ import annotations

import pytest

from swarph_cli.redact import redact_text_forced as cut

# Card #2222: every fixture is assembled from fragments at runtime so no
# contiguous scanner-shaped literal sits in this file (generic-api-key
# stays active here; no allowlist entry for this file). Runtime values are
# byte-identical to the previous contiguous literals.
URI_SECRET = "abcDEF1" + "234ghijK" + "LMN5678"
ASSIGN_SECRET = "AbCdEfGh" + "1234IjKlM" + "nOp5678Qr"
RUN_SECRET = "T0fLjg7UX" + "AzIgDU6dO" + "btOn6Sjwx" + "Z6mzLO4IW" + "jKo9"
FLAG_SECRET = "MySecretValue123AbC456XyZ789"

MARKER_PREFIXES = [
    "password=",
    "",
]


@pytest.mark.parametrize("prefix", MARKER_PREFIXES)
@pytest.mark.parametrize("marker", [
    "[REDACTED:CLI_PASSWORD]",
    "[REDACTED:FAKECLASS]",
    "[REDACTED:X9]",
    "[REDACTED]",
    "[REDACTED:CUSTOM:MYRULE]",
    "[REDACTED:HUNTER]",
])
def test_a_uri_credential_behind_a_marker_is_cut(prefix, marker):
    text = f"{prefix}{marker}https://user:{URI_SECRET}@host1.example/x"
    out = cut(text)
    assert URI_SECRET not in out, text
    assert cut(out) == out


@pytest.mark.parametrize("marker", [
    "[REDACTED:CLI_PASSWORD]",
    "[REDACTED:FAKECLASS]",
    "[REDACTED:X9]",
])
def test_a_key_value_pair_behind_a_marker_is_cut(marker):
    text = f"{marker}password={ASSIGN_SECRET}"
    out = cut(text)
    assert ASSIGN_SECRET not in out, text
    assert cut(out) == out


@pytest.mark.parametrize("marker", ["[REDACTED:FAKECLASS]", "[REDACTED:X9]"])
def test_a_glued_flag_value_behind_a_marker_is_cut(marker):
    for text in (f"token={marker}-p{FLAG_SECRET}",
                 f"{marker}--token{ASSIGN_SECRET}"):
        out = cut(text)
        assert FLAG_SECRET not in out and ASSIGN_SECRET not in out, text
        assert cut(out) == out


@pytest.mark.parametrize("marker", ["[REDACTED:X9]", "[REDACTED:HUNTER]"])
def test_a_bare_high_entropy_run_behind_a_marker_is_cut(marker):
    text = f"{marker}{RUN_SECRET}"
    out = cut(text)
    assert RUN_SECRET not in out, text
    assert cut(out) == out


@pytest.mark.parametrize("text", [
    "[REDACTED:X9] run port=5432 the value",
    "password=[REDACTED:CLI_PASSWORD] run port=5432",
    "[REDACTED:HUNTER] run port=5432 the value",
])
def test_innocent_prose_behind_a_marker_stands(text):
    out = cut(text)
    assert out == text
    assert cut(out) == out


def test_a_spaced_secret_behind_a_known_marker_is_cut_on_merits():
    out = cut(f"password=[REDACTED:CLI_PASSWORD] {ASSIGN_SECRET}")
    assert ASSIGN_SECRET not in out
    assert cut(out) == out


# ── The pair-pass faults (red before the repair) ────────────────────────────

def test_a_marker_inside_is_no_pair_user():
    """``REDACTED:`` inside ``[REDACTED:HUNTER]`` must not become a user."""
    text = ("password=[REDACTED:HUNTER]EQ9wXlZPnJ-p-=0Megcf8-Ro0yMb4Guser6@example.com:"
            "wR99SUtBAmxoL3Cvp_;-uZ=xg+g=cKEO4vYylTwP3XkDMpNBy+OIS6oVoI6ckPkQUccZK;"
            "user4@example.com:ag92pOrbVPEH=8exLDeOeDC")
    out = cut(text)
    assert out == ("password=[REDACTED:DSN_CREDENTIAL];"
                   "-uZ=xg+g=[REDACTED:HIGH_ENTROPY];"
                   "user4@example.com:ag92pOrbVPEH=8exLDeOeDC"), out
    assert cut(out) == out


def test_a_pair_does_not_span_separators_behind_a_marker():
    text = ("password=[REDACTED:X9]|user9@example.com:RfwD82=+WX0PRw0jVKaLp80H;"
            "--userJlfYbJh9hmYfSR-Mxg19ZYt5FRpQVoKN;"
            "user6@example.com:7GC+0/hxFGkcgpAaVIsRWxBOT8uy1UUWXtDHrRCjLt2Ji")
    out = cut(text)
    assert out == ("password=[REDACTED:DSN_CREDENTIAL];"
                   "--userJlfYbJh9hmYfSR-Mxg19ZYt5FRpQVoKN;"
                   "user6@example.com:[REDACTED:HIGH_ENTROPY]"), out
    assert cut(out) == out


def test_an_open_marker_inside_is_no_pair_user():
    """Same fault, small: the pair pass must not start inside ``[REDACTED:HUNTER]``.

    The marker is open (``HUNTER`` names no class), so the single pass still
    treats its inside as surrounding text, exactly like the old filter; only
    the pair pass is refused the marker interior.
    """
    text = "[REDACTED:HUNTER]zzuser6@example.commm:xxyy@zz.ww"
    out = cut(text)
    assert out == "[REDACTED:[REDACTED:URI_CREDENTIAL]@example.commm:xxyy@zz.ww", out
    # Two runs, like the old filter: the first run spends the marker interior
    # as the user, the second cuts the address it uncovers.
    out2 = cut(out)
    assert out2 == ("[REDACTED:[REDACTED:URI_CREDENTIAL]@example.commm:"
                    "[REDACTED:URI_CREDENTIAL]@zz.ww"), out2
    assert cut(out2) == out2


def test_a_custom_marker_is_left_to_the_single_pass():
    text = "[REDACTED:CUSTOM:MYRULE]zz9@example.commm:xxyy@zz.ww"
    out = cut(text)
    assert out == "[REDACTED:CUSTOM:MYRULE]zz9@example.commm:[REDACTED:URI_CREDENTIAL]@zz.ww", out
    assert cut(out) == out


def test_a_pair_right_behind_a_marker_is_still_cut():
    """The guard blocks the marker itself, not the addresses behind it."""
    first, second = "HunterAlpha111", "HunterBeta2222"
    text = ("[REDACTED:AWS_KEY]bob:" + first + "@db.example"
            + "bob:" + second + "@db.example")
    out = cut(text)
    assert first not in out, out
    assert second not in out, out
    assert cut(out) == out


# ── The pair-neighbour faults (red before the repair) ────────────────────────

RUN47 = "6AzsDx5nLHH_hmb5H_UVCSeyY5jb30fk6OxsM8lacOMf-8T"
TAIL = "-p-FTkznvucgePbotTE5PC9SCmJVSpJ07j2gI"
def _aws_key(body):
    return "AK" + "IA" + body


KEY1 = _aws_key("QPHZJQGW9VLOVWVJ")
KEY2 = _aws_key("01UYA4EOIRFTD25X")


def test_a_run_glued_left_of_a_pair_is_cut_with_it():
    """`run=PAIR`: the old filter cut the run through `=A`; the pair must
    not strand it."""
    text = "user6@example.com:" + RUN47 + "=" + KEY1 + KEY2
    out = cut(text)
    assert RUN47 not in out, out
    assert KEY1 not in out, out
    assert KEY2 not in out, out
    assert cut(out) == out


def test_a_tail_glued_right_of_a_pair_is_cut_with_it():
    """`PAIRtail`: the second run would cut the tail behind the fresh
    marker, so the first run cuts it already."""
    text = KEY1 + KEY2 + TAIL + "=gA4dOKsKPAPn"
    out = cut(text)
    assert TAIL not in out, out
    assert KEY1 not in out, out
    assert KEY2 not in out, out
    assert cut(out) == out


def test_a_tail_glued_left_of_a_pair_is_cut_with_it():
    """`tail+PAIR`: the second run would cut the tail before the fresh
    marker, so the first run cuts it already."""
    key3 = _aws_key("FBPGRHX1O5J19T6L")
    key4 = _aws_key("DDI3XCNQKRSPK0LE")
    text = "--KdvEHrbkhMRQbp3I7382QprD+" + key3 + key4
    out = cut(text)
    assert "KdvEHrbkhMRQbp3I7382QprD" not in out, out
    assert key3 not in out, out
    assert key4 not in out, out
    assert cut(out) == out


def test_a_value_glued_left_of_a_pair_is_cut_with_it():
    key3 = _aws_key("0NCBNYJJ203SUH6X")
    key4 = _aws_key("IFHBNM9FFRYT2AZN")
    text = "Npwd: --4ZBH5JR203RQoaYMXnbeIbvKK+" + key3 + key4
    out = cut(text)
    assert "4ZBH5JR203RQoaYMXnbeIbvKK" not in out, out
    assert key3 not in out, out
    assert key4 not in out, out
    assert cut(out) == out
