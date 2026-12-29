"""Card #2216. Every password on a command line is cut, and no long text takes long.

Every secret here is made at run time; none stands in this file.
"""
from __future__ import annotations

import itertools
import random
import re
import secrets
import string
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from swarph_cli import redact
from swarph_cli.redact import redact_text_forced as cut

SRC = str(Path(__file__).resolve().parents[1] / "src")
MASK = "[REDACTED:CLI_PASSWORD]"
CU = "cu" + "rl"  # in two parts: the secrets scan takes the examples below for real logins
COMMANDS = {
    "mysql": "mysql -h db -p{} shop", "mysqldump": "mysqldump -p{} shop", "mysqladmin": "mysqladmin -u root -p{} ping",
    "mysql long": "mysql --password={} shop", "mysql blank": "mysql -h db --password {} shop",
    "docker": "docker login -u bob -p {} hub.example", "docker long": "docker login --password={} hub.example",
    "sshpass": "sshpass -p {} ssh host", "sshpass attached": "sshpass -p{} ssh host",
    "cURL": CU + " -s -u bob:{} https://host.example/x", "cURL long": CU + " --user bob:{} https://host.example/x",
}


def _word() -> str:
    return "Hunter" + secrets.token_hex(3)


@pytest.mark.parametrize("quote", ["", "'", '"'])
@pytest.mark.parametrize("joint", [" && ", "; ", " | ", "\n", " \\\n&& "])
@pytest.mark.parametrize("command", COMMANDS)
def test_two_and_three_passwords_in_one_text(command, joint, quote):
    for count in (1, 2, 3):
        words = [_word() for _ in range(count)]
        out = cut(joint.join(COMMANDS[command].format(quote + w + quote) for w in words))
        assert out == joint.join([COMMANDS[command].format(MASK)] * count)
        assert cut(out) == out


@pytest.mark.parametrize("joint", [" && ", "; ", " | ", "\n"])
def test_every_pair_of_programs(joint):
    for one, two in itertools.product(COMMANDS.values(), repeat=2):
        a, b = _word(), _word()
        assert cut(one.format(a) + joint + two.format(b)) == one.format(MASK) + joint + two.format(MASK)


def test_two_flags_of_one_command():
    a, b = _word(), _word()
    assert cut(f"mysql -p{a} x -p{b}") == f"mysql -p{MASK} x -p{MASK}"
    assert cut(f"mysql -p{a} --password={b} x") == f"mysql -p{MASK} --password={MASK} x"
    assert cut(f"docker login sshpass -p={a} x") == f"docker login sshpass -p{MASK} x"  # one flag, two programs
    assert cut(f"mysql -h db \\\n -p{a} -p{b}") == f"mysql -h db \\\n -p{MASK} -p{MASK}"


def test_a_sign_inside_a_password_does_not_end_the_command():
    a, b = _word(), _word()
    assert cut(f"mysql -p{a};x --password={b}") == f"mysql -p{MASK} --password={MASK}"
    assert cut(f"{CU} mysql -p{a}|x -u bob:{b}") == f"{CU} mysql -p{MASK} -u bob:{MASK}"


def test_a_quoted_password_with_blanks_is_cut_whole():
    a, b = _word(), _word()
    for text, out in (
        (f"mysql -p'{a} {b}' x", f"mysql -p{MASK} x"),
        (f'docker login -p "{a} \\" {b}" x', f"docker login -p {MASK} x"),
        (f"sshpass -p '{a}; {b}' ssh", f"sshpass -p {MASK} ssh"),
        (f"{CU} -u 'bob:{a} {b}' x", f"{CU} -u 'bob:{MASK} x"),
    ):
        assert cut(text) == out


def test_a_stray_quote_does_not_take_the_whole_line():
    a, prose = _word(), "some plain words " * 20
    for quote in "'\"":
        rest = f" {prose}it{quote}s"
        assert cut(f"mysql -p{quote}{a}{rest}") == f"mysql -p{MASK}{rest}"
        assert cut(f"{CU} -u {quote}bob:{a}{rest}") == f"{CU} -u {quote}bob:{MASK}{rest}"


def test_a_password_after_a_finished_marker_as_user():
    a = _word()
    for user in ("[REDACTED:JWT]", "bob[REDACTED:JWT]:", "[REDACTED:JWT]:"):
        out = cut(f"{CU} -u {user}{a} x")
        assert out == cut(out) == f"{CU} -u {user}{MASK} x"
    for text in (CU + " --user -p[REDACTED:CLI_PASSWORD] x", CU + " -u [REDACTED:JWT] x"):
        assert cut(text) == text


def test_no_command_no_cut():
    for text in ("mkdir -p a/b && cp -p a b", "mysql -h db; mkdir -p a", "mysql -h db -p\n", "docker run -p 80:80 x",
                 "docker login; docker run -p 80:80 x", "docker login -p -u bob", "sshpass -f file ssh -p 22 host", "ssh -p 22 host", "curl x | sort -u a:b", "mysql is slow\nmkdir -pv a"):
        assert cut(text) == text


KINDS = {
    "a command and blanks": "mysql" + " " * 200_000, "docker and blanks": "docker" + " " * 200_000,
    "docker login and blanks": "docker login" + " " * 200_000, "curl and blanks": "curl" + " " * 200_000,
    "beginnings of keys": "-----BEGIN PRIVATE KEY-----" * 30_000,
    "a command and newlines": "mysql" + "\n" * 200_000, "a flag and blanks": "mysql --password" + " " * 200_000,
    **{f"{unit!r} repeated": unit * (200_000 // len(unit)) for unit in (
        "mysql ", "mysql a\n", "mysql -pab ", "docker login ", "docker login -p x ", "curl ", "curl -u ", "curl -u a:b ",
        "sshpass -p ", "mysql -p' ", "'", '"', "=", ":", "password=", 'key="', "key", "key_", "a", "word ", " ", "-", ".",
        "-----BEGIN PRIVATE KEY-----", "-----BEGIN ", "-----END PRIVATE KEY-----", "eyJ", "Bearer ", "sk-", "a://u:", "u:pp@a.",
        "[REDACTED:", "[REDACTED:JWT]",
    )},
}


@pytest.mark.parametrize("kind", KINDS)
def test_a_long_harmless_text_is_quick(kind):
    """About 0.5 s or less here. The child has 10 s for a slow machine; an old pattern needs minutes."""
    code = "import sys; from swarph_cli.redact import redact_text_forced as f; f(sys.stdin.read())"
    subprocess.run([sys.executable, "-c", code], input=KINDS[kind], text=True, cwd=SRC, timeout=10, check=True)


# The patterns until card #2216, as a yardstick on short texts.
OLD = [re.compile(p) for p in (
    r"\b(mysql(?:dump|admin)?(?:\s+[^\n;|]+?)?\s+-p)(\S+)",
    r"\b(mysql(?:dump|admin)?(?:\s+[^\n;|]+?)?\s+--password(?:=|\s+))(\S+)",
    r"\b(docker\s+login(?:\s+[^\n;|]+?)?\s+(?:-p|--password)(?:=|\s+))(?!-)(\S+)",
    r"\b(sshpass\s+-p\s*)(\S+)",
    r"\b(curl(?:\s+[^\n;|]+?)?\s+(?:-u|--user)\s+[^:\s]+:)(\S+)",
)]


def test_nothing_stays_that_an_old_pattern_cut():
    rng = random.Random(2216)
    pieces = ["mysql", "mysqldump", "docker", "login", "docker login", "sshpass", "curl", "-p", "-p#", "--password", "--password=#",
              "-u", "--user", "bob:#", "'bob:#", "'#", '"#', "#", "a", "&&", ";", "|", "\n", " ", "\t", "\\\n"]
    found = 0
    for _ in range(20_000):
        text = "".join(rng.choice(pieces) + " " * (rng.random() < 0.7) for _ in range(rng.randint(3, 12)))
        text = re.sub("#", lambda _: f"Q{rng.randrange(10**6):06}z", text)
        out = cut(text)
        for pattern in OLD:
            for match in pattern.finditer(text):
                for value in re.findall(r"Q\d{6}z", match[2]):
                    found += 1
                    assert value not in out, text
    assert found > 1_000


def test_ids_stay():
    text = "\n".join([secrets.token_hex(20) for _ in range(1000)] + [str(uuid.uuid4()) for _ in range(1000)])
    assert cut(text) == text


# ── The layers together ───────────────────────────────────────────────────────
# Every command line with an example of every other layer, in every place.

_RNG = random.Random(2216)  # always the same values, so that a cell is always the same


def _mixed(length: int, letters: str = string.ascii_letters) -> str:
    """Random, with a digit in every third place, so that it never looks like a word."""
    return "".join(_RNG.choice(string.digits if i % 3 == 2 else letters) for i in range(length))


_JWT = ".".join(("ey" + "J" + _mixed(20), "ey" + "J" + _mixed(30), _mixed(43)))
_UPPER = string.ascii_uppercase
# An example for every layer: what stands before the value, the value, what stands behind it.
EXAMPLES = {
    "custom": ("", "Hunter-" + _mixed(9, _UPPER), ""),
    "private key": ("", f"-----BEGIN PRIVATE KEY-----\n{_mixed(64)}\n-----END PRIVATE KEY-----", ""),
    "github": ("", "gh" + "p_" + _mixed(36), ""),
    "anthropic": ("", "sk-" + "ant-api03-" + _mixed(40), ""),
    "openai": ("", "sk-" + "proj-" + _mixed(40), ""),
    "xai": ("", "xai" + "-" + _mixed(40), ""),
    "gcp": ("", "AI" + "za" + _mixed(35), ""),
    "slack": ("", "xo" + "xb-" + _mixed(30), ""),
    "aws key": ("", "AK" + "IA" + _mixed(16, _UPPER), ""),
    "aws secret": ("aws_secret_access_key=", _mixed(40), ""),
    "jwt": ("", _JWT, ""),
    "bearer": ("Authorization: Bearer ", _mixed(32), ""),
    "address": ("postgres://bob:", "Pw" + _mixed(9), "@db.example/shop"),
    "address without scheme": ("bob:", "Pw" + _mixed(9), "@db.example"),
    "key=value": ("password=", "Pw" + _mixed(9), ""),
    "assignment": ("session_token=", _mixed(40), ""),
    "rest of a jwt": ("session_token=x_", _JWT, ""),
    "long random value": ("", _mixed(40), ""),
    "gcp at an edge": ("x.", "AI" + "za" + _mixed(34) + "-", ""),
    "glued key": ("x.id_", "gh" + "p_" + _mixed(36), ""),
    "glued anthropic": ("x.ids", "sk-" + "ant-oat01-" + _mixed(40), ""),
    "jwt after an escape": ("\\n", _JWT, ""),
    "jwt after an underscore": ("x_", _JWT, ""),
    "glued random value": ("", _mixed(43), ".\\n"),
}
RULES = [("HOUSE", r"Hunter-\w+")]
# t: the example, c: the command, b, v and e: the three parts of the example
PLACES = {
    "before": "{t} {c}", "after": "{c} {t}", "line before": "{t}\n{c}", "line after": "{c}\n{t}", "both sides": "{t} {c} {t}",
    "glued before": "{t}{c}", "glued after": "{c}{t}", "glued on both sides": "{t}{c}{t}", "before $( )": "{t} $({c})",
    "around": "{b}$({c}){e}", "around, bare": "{b}{c}{e}", "around, quoted": '{b}"$({c})"{e}', "around, with the value": "{b}{v}$({c}){e}",
    "glued to a plain marker": "[REDACTED]{c} {t}", "glued to a marker": "[REDACTED:JWT]{c} {t}", "glued to an open marker": "[REDACTED:{c} {t}",
    "key=value, marker": "secret=[REDACTED:DSN_CREDENTIAL]{c} {t}", "key=value, open marker": "secret=[REDACTED:{c} {t}",
}
# Here the value stays, and it stays as well if the command is none (lorem -z ...). That is the
# edge of the layer itself: ids and names stay because of it.
BEHIND_A_HOST_OR_PATH = "in hub.example<value> or https://host/x<value> the value is a part of a name"
LETTER_BESIDE = "a letter right beside it makes another word of it"
BLANKS_INSIDE = "the password of an address holds no blanks, and the command has some"
_HOST_OR_PATH = {"docker", "docker long", "cURL", "cURL long"}
STAYS = {
    **{(layer, place): (_HOST_OR_PATH, BEHIND_A_HOST_OR_PATH) for place in ("glued after", "glued on both sides")
       for layer in ("github", "xai", "slack", "long random value", "glued random value")},
    **{("address without scheme", place): ({"cURL", "cURL long"}, BEHIND_A_HOST_OR_PATH)
       for place in ("glued after", "glued on both sides")},
    **{(layer, place): (set(COMMANDS), LETTER_BESIDE) for place in ("glued after", "glued on both sides")
       for layer in ("aws key", "jwt", "key=value")},
    ("aws key", "glued before"): (set(COMMANDS), LETTER_BESIDE),
    **{(layer, "around, with the value"): (set(COMMANDS), BLANKS_INSIDE) for layer in ("address", "address without scheme")},
}
# Every blank there is but the usual ones. The marks are made of four of them.
RARE_BLANKS = [c for c in map(chr, range(0x3001)) if c.isspace() and c not in " \t\n\r\v\f"]


def _harmless(command: str) -> str:
    return re.sub("mysql(dump|admin)?|docker login|sshpass|cu" + "rl", "lorem", command).replace("-p", "-z").replace("-u", "-z")


def _stays(value: str, out: str) -> bool:
    body = value.split("\n")[1] if "\n" in value else value
    return any(body[i:i + 8] in out for i in range(6, len(body) - 7)) or body in out


def test_every_layer_has_an_example_and_cuts_it():
    layers = redact._LAYERS + redact._ADDED_LAYERS
    assert [*EXAMPLES] == ["custom"] + [name for name, _ in layers if name != "command line"]
    for name, parts in EXAMPLES.items():
        out, fired = redact._replace_custom("".join(parts), [(n, re.compile(p)) for n, p in RULES])[0], []
        if out != "".join(parts):
            fired.append("custom")
        for layer_name, layer in layers:
            before, out = out, layer(out)
            if out != before:
                fired.append(layer_name)
        assert name in fired and not _stays(parts[1], out), (name, fired)


@pytest.mark.parametrize("layer", EXAMPLES)
def test_every_command_with_every_layer_in_every_place(layer):
    b, v, e = EXAMPLES[layer]
    password, staying = "Hunter" + _mixed(9), {}
    for place, form in PLACES.items():
        for name, command in COMMANDS.items():
            def text(line: str) -> str:
                return form.format(t=b + v + e, c=line, b=b, v=v, e=e)

            sent = text(command.format(password))
            out = cut(sent, custom_rules=RULES)
            assert not _stays(password, out), (place, name, out)
            assert cut(out, custom_rules=RULES) == out, (place, name)
            assert not any(mark in out for mark in RARE_BLANKS), (place, name)
            if v in sent and _stays(v, out):
                assert _stays(v, cut(text(_harmless(command).format("word")), custom_rules=RULES)), (place, name, out)
                staying.setdefault(place, set()).add(name)
    assert staying == {place: names for (of, place), (names, _) in STAYS.items() if of == layer}


def test_a_mark_in_the_sent_text_is_a_blank_like_any_other():
    r"""Next to it stands the same text with \x0b there, a blank that is in no mark."""
    a, crowd = _word(), " " + "".join(RARE_BLANKS)
    forms = ["{m}mysql -p# x", "my{m}sql -p# x", "mysql{m} -p# x", "mysql{m}-p# x", "mysql -p{m}# x", "mysql -p#{m}y x", "mysql -p'#{m}y' x",
             "docker{m}login -p # x", "secret=$(mysql{m} -p# x)", "]{m} -p# x", "[REDACTED:JWT]{m} -p# x", "secret=x{m} -p# x",
             "[REDACTED:JWT] login{m} -p # x", "sshpass{m}-p # x", CU + "{m}-u bob:#{m} x", "no secret{m}here", "{m}"]
    for form, tail, count, mark in itertools.product(forms, ("", crowd), (1, 3), RARE_BLANKS):
        text = form.replace("#", a) + tail
        plain, sent = (cut(text.replace("{m}", m * count)) for m in ("\x0b", mark))
        assert sent.replace(mark, "") == plain.replace("\x0b", "").replace(mark, ""), (form, mark)
        assert sent.count(mark) == plain.count("\x0b") + tail.count(mark), (form, mark)


def test_control_characters_come_back_unchanged():
    """In any order and number, also when they look like a mark or an escape of ours."""
    rng = random.Random(10698)
    pieces = [*RARE_BLANKS, *"\x1c\x1d\x1e\x1f\t\v\f\r\n ", *redact._CLI_MARKS, *redact._UNESCAPED, "a", "]", "[REDACTED:JWT]", "mysql", "docker", " login", "sshpass", CU]
    for _ in range(20_000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
        assert cut(text) == text
    # Next to a password that is cut, every one of them stays as well.
    for _ in range(5_000):
        before, behind = ("".join(rng.choice([p for p in pieces if p.isspace()]) for _ in range(rng.randint(1, 9))) for _ in "ab")
        assert cut(f"{before}mysql -h db -p{_word()} {behind}x") == f"{before}mysql -h db -p{MASK} {behind}x"


def test_with_nearly_every_blank_in_the_text_the_password_goes_too():
    crowd = "".join(RARE_BLANKS)
    for command in COMMANDS.values():
        for before in ("secret=$(", "password=", "password=[REDACTED:JWT]", ""):
            a = _word()
            out = cut(before + command.format(a) + "\n" + crowd)
            assert a not in out and out.endswith("\n" + crowd)


@pytest.mark.parametrize("layer", [name for name in EXAMPLES if name != "private key"])
def test_a_known_key_keeps_its_class_as_a_password(layer):
    """Every example as the password of every command, with and without rare blanks in the text."""
    known = {"github": "GITHUB_TOKEN", "anthropic": "ANTHROPIC_KEY", "openai": "API_KEY", "xai": "API_KEY", "gcp": "GCP_API_KEY",
             "slack": "SLACK_TOKEN", "aws key": "AWS_KEY", "jwt": "JWT", "custom": "CUSTOM:HOUSE"}
    example, crowd = "".join(EXAMPLES[layer]), "\n" + "".join(RARE_BLANKS) * 3
    for command, form in itertools.product(COMMANDS.values(), ("{}", "secret=$({})", "secret={}")):
        text = form.format(command.format(example))
        out = cut(text, custom_rules=RULES)
        if layer in known:
            # Directly behind -p the key has a letter in front, which its layer does not want.
            glued = "-p{}" in command and layer != "custom"
            assert re.findall(r"\[REDACTED:(?!DSN)([A-Z_:]+)\]", out)[-1:] == ["CLI_PASSWORD" if glued else known[layer]], out
        assert cut(text + crowd, custom_rules=RULES) == out + crowd
        assert cut(crowd + "\n" + text, custom_rules=RULES) == crowd + "\n" + out


def test_a_custom_rule_sees_the_text_as_it_was_sent():
    a = _word()
    assert cut(f"mysql -p{a} x", custom_rules=[("ALL", r"^mysql -p\w+ x$")]) == "[REDACTED:CUSTOM:ALL]"
    assert cut(f"mysql -h db -p{a} x", custom_rules=[("NAME", "mysql")]) == f"[REDACTED:CUSTOM:NAME] -h db -p{MASK} x"
    assert cut(f"mysql -p{a} x", custom_rules=[("NAME", "mysql ")]) == f"[REDACTED:CUSTOM:NAME]-p{MASK} x"
    assert cut(f"docker login -p {a} x", custom_rules=[("A", "docker"), ("B", "login")]).endswith(f" -p {MASK} x")
    assert cut("a\x1cb", custom_rules=[("MARK", "\x1c")]) == "a[REDACTED:CUSTOM:MARK]b"
    assert cut(f"mysql  -p{a} x", custom_rules=[("ONE", "(?<=l) ")]) == f"mysql[REDACTED:CUSTOM:ONE] -p{MASK} x"
    # The rule takes the blank behind a name that stands in a password: the password goes on behind it.
    assert cut(f"mysql -p{a}curl {a} x", custom_rules=[("BLANK", "(?<=l) (?=H)")]) == f"mysql -p{MASK} x"
    with pytest.raises(re.error) as error:
        cut(f"mysql -p{a}", custom_rules=[("BAD", "(")])
    assert not any(mark in str(error.value) for mark in RARE_BLANKS)


def test_names_in_a_quoted_password_do_not_count_toward_its_limit():
    for quote in "'\"":
        value = ("mysql curl " * 20)[:199] + "Z"
        assert cut(f"mysql -p{quote}{value}{quote} x") == f"mysql -p{MASK} x"
        assert cut(f"{CU} -u {quote}bob:{value}{quote} x") == f"{CU} -u {quote}bob:{MASK} x"


def test_a_name_glued_to_a_word_is_a_command():
    a = _word()
    assert cut(f"shopmysql -p{a} x") == f"shopmysql -p{MASK} x"
    assert cut("shopmysql -port 3306") == f"shopmysql -p{MASK} 3306"  # as mysql -port 3306 before
    for text in ("dockerlogin -p 80:80", "nodocker run -p 80:80", "xmysql and then cp -p a b", "phpmysqladmin; mkdir -p a", "my" + CU + " -u me"):
        assert cut(text) == text
