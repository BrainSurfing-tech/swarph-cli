"""Card #2186: a known key directly after an id prefix is blocked and named by its own class.

The keys are invented and put together at run time from fixed random seeds. The assertions
on generated keys compare counts and class names, so a failing test prints no key.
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

ID_PREFIXES = ("req_", "msg_", "toolu_")
_ALNUM = string.ascii_letters + string.digits
_URLSAFE = _ALNUM + "-_"
_UPPER = string.ascii_uppercase + string.digits


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwt(rng: random.Random) -> str:
    head = {"alg": "HS256", "typ": "JWT", "kid": "".join(rng.choices(_ALNUM, k=8))}
    body = {"sub": str(rng.randrange(10**9)), "name": "".join(rng.choices(_ALNUM, k=12))}
    return ".".join([_b64(json.dumps(head).encode()), _b64(json.dumps(body).encode()), _b64(rng.randbytes(32))])


def _pem(rng: random.Random) -> str:
    lines = ["".join(rng.choices(_ALNUM + "+/", k=64)) for _ in range(6)]
    return "\n".join(["-----BEGIN " + "PRIVATE KEY-----", *lines, "-----END " + "PRIVATE KEY-----"])


def _form(prefix: str, size: int, alphabet: str = _ALNUM):
    return lambda rng: prefix + "".join(rng.choices(alphabet, k=size))


# Form -> the class the refusal has to name, and how to make a key.
_KEYS = {
    "github-ghp": ("GitHub", _form("gh" + "p_", 36)),
    "github-gho": ("GitHub", _form("gh" + "o_", 36)),
    "github-ghu": ("GitHub", _form("gh" + "u_", 36)),
    "github-ghs": ("GitHub", _form("gh" + "s_", 36)),
    "github-ghr": ("GitHub", _form("gh" + "r_", 36)),
    "github-pat": ("GitHub", _form("github" + "_pat_", 40)),
    "openai-48": ("API key", _form("sk" + "-", 48)),
    "openai-proj": ("API key", _form("sk" + "-proj-", 43, _URLSAFE)),
    "xai-43": ("API key", _form("x" + "ai-", 43, _URLSAFE)),
    "xai-80": ("API key", _form("x" + "ai-", 80)),
    "google": ("GCP (Google Cloud)", _form("AI" + "za", 35, _URLSAFE)),
    "slack-xoxp": ("Slack", _form("xox" + "p-", 48)),
    "jwt": ("JWT", _jwt),
    "aws-akia": ("AWS", _form("AK" + "IA", 16, _UPPER)),
    "aws-asia": ("AWS", _form("AS" + "IA", 16, _UPPER)),
    "anthropic": ("Anthropic", _form("sk" + "-ant-", 43, _URLSAFE)),
    "anthropic-api03": ("Anthropic", _form("sk" + "-ant-api03-", 43, _URLSAFE)),
    "anthropic-oat01": ("Anthropic", _form("sk" + "-ant-oat01-", 40, _URLSAFE)),
    "pem": ("PEM private key", _pem),
    "custom": ("custom-rule credential", _form("AC" + "ME-", 24)),
}


def _keys(form: str, count: int = 100) -> list[str]:
    rng = random.Random(f"2186 {form}")
    return [_KEYS[form][1](rng) for _ in range(count)]


def _named(prompt: str, capsys) -> str:
    """The classes the real hook names in its refusal, or "" for a prompt that passes."""
    assert secret_guard.run_hook(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": prompt})) == 0
    out = capsys.readouterr()
    assert out.err == ""
    if not out.out:
        return ""
    reply = json.loads(out.out)
    assert reply["decision"] == "block"
    return re.search(r"appears to contain (.*) credential material", reply["reason"]).group(1)


@pytest.mark.parametrize("prompt", ["look at %s please", "see %s.", '{"id": "%s"}', "token=%s"])
@pytest.mark.parametrize("id_prefix", ID_PREFIXES)
@pytest.mark.parametrize("form", _KEYS)
def test_a_known_key_after_an_id_prefix_is_blocked_and_named(form, id_prefix, prompt, capsys, monkeypatch):
    monkeypatch.setenv("SWARPH_REDACT_CUSTOM_RULES", json.dumps([["acme", "AC" + "ME-[A-Za-z0-9]{24}"]]))
    names = Counter(_named(prompt % (id_prefix + key), capsys) for key in _keys(form))
    assert names == {_KEYS[form][0]: 100}


@pytest.mark.parametrize("prompt", ["look at %s please", "%s", "Bearer %s", "token=%s"])
@pytest.mark.parametrize("end", ["-", "--"])
def test_a_google_key_that_ends_in_a_hyphen_is_blocked(end, prompt, capsys):
    """The shape of an id stops before a closing hyphen, so the guard must look past it."""
    keys = [key[: -len(end)] + end for key in _keys("google")]
    assert sum(_named(prompt % (i + key), capsys) == "" for i in ID_PREFIXES for key in keys) == 0


@pytest.mark.parametrize("id_prefix", ID_PREFIXES)
def test_no_ordinary_id_is_blocked(id_prefix, capsys):
    rng = random.Random(id_prefix)
    sizes = (24, 26, 28, 32, 36, 40, 43, 48, 57)
    ids = [id_prefix + "".join(rng.choices(_ALNUM, k=size)) for size in sizes for _ in range(150)]
    ids += [f"{id_prefix}01{rng.randbytes(size).hex()}" for size in (12, 16) for _ in range(50)]
    texts = [redact_text(i) for i in ids]
    assert sum(t == "[REDACTED:HIGH_ENTROPY]" for t in texts) > 1_000  # the guard has to let these through
    assert sum(t not in (i, "[REDACTED:HIGH_ENTROPY]") for i, t in zip(ids, texts)) == 0
    for prompt in ("look at %s please", "see %s.", '{"id": "%s"}', "token=%s", "Bearer %s", "open %s.json now", "%s-"):
        assert sum(_named(prompt % i, capsys) != "" for i in ids) == 0


@pytest.mark.parametrize("prefix", ["key_", "sess_", "id_", "call_", "xreq_", "msgs_", ""])
def test_only_the_three_id_prefixes_let_a_random_value_pass(prefix, capsys):
    rng = random.Random(prefix)
    values = [prefix + "".join(rng.choices(_ALNUM, k=43)) for _ in range(100)]
    cut = [v for v in values if redact_text(v) == "[REDACTED:HIGH_ENTROPY]"]
    assert len(cut) > 90
    assert Counter(_named(f"look at {v} please", capsys) for v in cut) == {"high-entropy secret": len(cut)}


@pytest.mark.parametrize("id_prefix", ID_PREFIXES)
def test_a_github_key_beside_an_id_with_a_known_class_is_still_named(id_prefix, capsys):
    """The ordinary id matters: only if an id is replaced does the guard scan a second time."""
    ordinary = "req_" + "aB3dE5" * 6
    keys = list(zip(_keys("github-ghp"), _keys("anthropic-api03")))
    for prompt in ("look at %s and %s please", "look at %s and %s of " + ordinary):
        for github, anthropic in keys:
            assert _named(prompt % (github, id_prefix + anthropic), capsys) == "GitHub, Anthropic"
            assert _named(prompt % (id_prefix + anthropic, github), capsys) == "Anthropic, GitHub"


def test_every_check_that_cuts_a_run_names_the_known_key_in_it():
    """Three checks give HIGH_ENTROPY. Each is asked with runs that it alone cuts."""
    runs = [i + key for i in ID_PREFIXES for key in _keys("github-ghp", 400)]
    older = [r for r in runs if redact._is_standalone_secret(r)]
    # "é" behind a key hides it from the provider pass, so the url-safe check gets it.
    newer = [r for r in runs if not redact._is_standalone_secret(r) and redact._holds_urlsafe_token(r)]
    assert len(older) > 900 and len(newer) > 50
    for texts, before, after in ((older, "", " x"), (newer, "", "é"), (runs, "token=", " x"), (runs, "my_key: '", "'")):
        named = Counter(redact_text(f"{before}{r}{after}") == f"{before}[REDACTED:GITHUB_TOKEN]{after}" for r in texts)
        assert named == {True: len(texts)}
    # After a letter, only the second Anthropic pattern knows this form.
    texts = [f"token=req_field{key}" for key in _keys("anthropic-oat01")]
    assert Counter(map(redact_text, texts)) == {"token=[REDACTED:ANTHROPIC_KEY]": 100}


def test_a_known_key_changes_the_name_of_a_cut_and_not_its_size(monkeypatch):
    rng = random.Random(2186)
    leads = ["".join(rng.choices(_URLSAFE, k=rng.randint(1, 40))) + rng.choice("_7") for _ in range(1_900)]
    keys = [key for form in _KEYS if form != "pem" for key in _keys(form)]
    texts = [f"{rng.choice(['', 'key=', 'a/'])}{lead}{key}{rng.choice(['', '-', '.', 'é', '=x'])} end" for lead, key in zip(leads, keys)]

    def kept(text: str) -> str:
        return re.sub(r"(\[REDACTED:\w+\])+", "#", redact_text(text))

    now = [kept(t) for t in texts]
    monkeypatch.setattr(redact, "_marker_for", lambda run, otherwise="[REDACTED:HIGH_ENTROPY]": otherwise)
    assert sum("#" in t for t in now) > 1_000
    assert sum(a != kept(t) for a, t in zip(now, texts)) == 0


def test_a_run_with_two_known_keys_names_both():
    texts = [f"token=req_{google}-x7{github}" for google, github in zip(_keys("google"), _keys("github-ghp"))]
    assert Counter(map(redact_text, texts)) == {"token=[REDACTED:GCP_API_KEY][REDACTED:GITHUB_TOKEN]": 100}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("see req_%s end", "see req_[REDACTED:JWT] end"),
        ("see trace-req_%s, end", "see trace-req_[REDACTED:JWT], end"),
        ("see session_%s", "see session_[REDACTED:JWT]"),
        ("token=req_%s end", "token=[REDACTED:JWT] end"),
        ("token='req_%s' end", "token='req_[REDACTED:JWT]' end"),
        ("token=[REDACTED:HIGH_ENTROPY].%s", "token=[REDACTED:HIGH_ENTROPY].[REDACTED:JWT]"),
        # A letter or a digit directly before it still hides a JWT; the docstring says so.
        ("see x%s end", "see x%s end"),
        ("see 7%s end", "see 7%s end"),
    ],
)
def test_a_jwt_after_an_underscore_is_cut_whole(before, after):
    assert sum(redact_text(before % key) != after.replace("%s", key) for key in _keys("jwt")) == 0


def test_a_known_key_inside_a_jwt_shape_after_an_id_keeps_its_class():
    texts = [jwt.rsplit(".", 1)[0] + "7" + github for jwt, github in zip(_keys("jwt"), _keys("github-ghp"))]
    assert sum(redact_text(f"see req_{t}") != "see req_[REDACTED:JWT][REDACTED:GITHUB_TOKEN]" for t in texts) == 0
    assert sum(redact_text(f"token=req_{t}") != "token=[REDACTED:GITHUB_TOKEN]" for t in texts) == 0


def test_long_runs_with_underscore_jwt_heads_do_not_hang():
    snippet = (
        "from swarph_cli.redact import redact_text\n"
        "e, marker = '_eyJ', '[REDACTED:HIGH_ENTROPY]'\n"
        "for text in (e * 250_000 + '.eyJ', '-req' + (e + 'aaaa') * 125_000 + '.eyJ', 'a_' * 500_000 + '.eyJ',\n"
        "             (e + 'aaaa.') * 110_000, (marker + '.eyJ') * 35_000, marker + '.eyJaaa.' + 'a' * 1_000_000):\n"
        "    assert redact_text(text) == text"
    )
    subprocess.run(
        [sys.executable, "-c", snippet],
        cwd=Path(__file__).resolve().parents[1] / "src",
        timeout=20,
        check=True,
    )
