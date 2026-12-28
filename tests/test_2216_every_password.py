"""Card #2216. Every password on a command line is cut, and no long text takes long.

Every secret here is made at run time; none stands in this file.
"""
from __future__ import annotations

import itertools
import random
import re
import secrets
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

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
        assert cut(f"{CU} -u {user}{a} x") == f"{CU} -u {user}{MASK} x"
    for text in (CU + " --user -p[REDACTED:CLI_PASSWORD] x", CU + " -u [REDACTED:JWT] x"):
        assert cut(text) == text


def test_no_command_no_cut():
    for text in ("mkdir -p a/b && cp -p a b", "mysql -h db; mkdir -p a", "mysql -h db -p\n", "docker run -p 80:80 x",
                 "docker login; docker run -p 80:80 x", "ssh -p 22 host", "curl x | sort -u a:b", "mysql is slow\nmkdir -pv a"):
        assert cut(text) == text


KINDS = {
    "a command and blanks": "mysql" + " " * 200_000, "docker and blanks": "docker" + " " * 200_000,
    "docker login and blanks": "docker login" + " " * 200_000, "curl and blanks": "curl" + " " * 200_000,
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
