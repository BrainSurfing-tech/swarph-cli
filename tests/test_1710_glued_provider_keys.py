"""Synthetic examples for the glued-provider pass."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarph_cli.redact import redact_text


@pytest.mark.parametrize(
    ("lead", "prefix", "body", "marker"),
    [
        ("field", "github" + "_pat_", "m" * 24, "GITHUB_TOKEN"),
        ("field7", "gh" + "p_", "m" * 24, "GITHUB_TOKEN"),
        ("field", "sk-" + "ant-api03-", "m" * 16, "ANTHROPIC_KEY"),
        ("field_", "sk-" + "ant-", "m" * 8, "ANTHROPIC_KEY"),
        ("field", "sk-" + "proj-", "m" * 16, "API_KEY"),
        ("field", "sk-" + "svcacct-", "m" * 16, "API_KEY"),
        ("field_", "sk-", "m" * 20, "API_KEY"),
        ("field7", "x" + "ai-", "m" * 16, "API_KEY"),
        ("field", "AI" + "za", "m" * 35, "GCP_API_KEY"),
        ("field_", "xox" + "b-", "m" * 8, "SLACK_TOKEN"),
        ("field7", "AK" + "IA", "M" * 16, "AWS_KEY"),
        ("field_", "AS" + "IA", "M" * 16, "AWS_KEY"),
    ],
)
def test_glued_key_leaves_preceding_text(lead, prefix, body, marker):
    assert redact_text(lead + prefix + body + " end") == f"{lead}[REDACTED:{marker}] end"


@pytest.mark.parametrize("form", ["api01", "api02", "api03", "admin01", "sid01", "oat01", "ort01", "apst01"])
def test_every_versioned_anthropic_form_is_cut_after_a_letter(form):
    assert redact_text("fieldsk-" + f"ant-{form}-" + "m" * 16 + " end") == "field[REDACTED:ANTHROPIC_KEY] end"


@pytest.mark.parametrize("text", ["desk-ant-colony-field-notes-v01", "task-ant-oat-milk-recipe-2026", "risk-ant-api-01-overview"])
def test_a_name_that_only_looks_like_an_anthropic_form_is_unchanged(text):
    assert redact_text(text) == text


@pytest.mark.parametrize("escape", ["\\n", "\\r", "\\t", "\\r\\n", "\\\\n"])
@pytest.mark.parametrize("parts", [2, 3])
def test_jwt_after_a_written_out_escape_is_cut(escape, parts):
    token = ".".join(["ey" + "J" + "m" * 20, "ey" + "J" + "n" * 30, "p" * 43][:parts])
    assert redact_text(f'"log": "a{escape}{token}{escape}b"') == f'"log": "a{escape}[REDACTED:JWT]{escape}b"'


def test_long_runs_after_a_written_out_escape_do_not_hang():
    snippet = (
        "from swarph_cli.redact import redact_text\n"
        "e = chr(92) + 'neyJ'\n"
        "for text in (e + 'a' * 1_000_000, e * 200_000, (e + 'aaaa.') * 100_000, e + 'eyJ' * 330_000):\n"
        "    assert redact_text(text) == text"
    )
    subprocess.run(
        [sys.executable, "-c", snippet],
        cwd=Path(__file__).resolve().parents[1] / "src",
        timeout=20,
        check=True,
    )


def test_glued_key_does_not_preempt_password_assignment():
    key = "sk-" + "ant-api03-" + "m" * 16
    line = "7" + key + "-password=" + "Synthetic-Passphrase"
    out = redact_text(line)
    assert "[REDACTED:ANTHROPIC_KEY]" in out
    assert "Synthetic-Passphrase" not in out
    assert "=[REDACTED:DSN_CREDENTIAL]" in out


def test_glued_key_does_not_preempt_uri_credentials():
    key = "sk-" + "ant-api03-" + "m" * 16
    line = "7" + key + "-postgres://user:Synthetic-Passphrase@db.example.com"
    out = redact_text(line)
    assert "[REDACTED:ANTHROPIC_KEY]" in out
    assert "Synthetic-Passphrase" not in out
    assert "[REDACTED:URI_CREDENTIAL]@db.example.com" in out


def test_a_custom_rule_named_like_an_aws_key_loses_its_name(monkeypatch):
    # Card #2213: else its marker could not be told from one that shields a real key.
    rule = ("V7" + "AK" + "IA" + "M" * 16, "custom")
    assert redact_text("custom", custom_rules=[rule]) == "[REDACTED:CUSTOM:UNNAMED]"
    monkeypatch.setenv("SWARPH_REDACT_CUSTOM_RULES", json.dumps([rule, ["b", "zebra"]]))
    assert redact_text("custom zebra") == "[REDACTED:CUSTOM:UNNAMED] [REDACTED:CUSTOM:B]"


def test_late_pass_cuts_a_key_inside_a_made_up_marker():
    text = "[REDACTED:field7" + "AK" + "IA" + "M" * 16 + "]"
    assert redact_text(text) == "[REDACTED:field7[REDACTED:AWS_KEY]]"


@pytest.mark.parametrize("lead", ["field", "value9"])
def test_bare_openai_prefix_inside_identifier_is_unchanged(lead):
    text = lead + "sk-" + "z" * 30
    assert redact_text(text) == text


def test_github_key_ending_inside_unicode_word_is_unchanged():
    text = "7" + "gh" + "p_" + "m" * 22 + "é"
    assert redact_text(text) == text


def test_blocked_word_end_does_not_retry_every_glued_start():
    snippet = (
        'from swarph_cli.redact import redact_text; '
        'text = ("q7" + "gh" + "p_") * 160_000 + "é"; '
        'assert redact_text(text) == text'
    )
    subprocess.run(
        [sys.executable, "-c", snippet],
        cwd=Path(__file__).resolve().parents[1] / "src",
        timeout=10,
        check=True,
    )
