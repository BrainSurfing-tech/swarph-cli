"""Never include user-supplied argv in credential-command parse errors."""
import argparse
import sys


VERBS = frozenset(("rotate", "whoami"))
REFUSAL = "invalid arguments: --token-file FILE required; argv credentials refused"


class CredentialArgumentError(Exception):
    pass


class CredentialParser(argparse.ArgumentParser):
    def error(self, message):
        raise CredentialArgumentError(REFUSAL) from None


def refuse():
    print(REFUSAL, file=sys.stderr)
    return 2


def parse_for_dispatch(build, argv):
    # Subparsers inherit the parent parser class. Valid payloads parse normally.
    if VERBS.isdisjoint(argv):
        return build().parse_args(argv)
    try:
        return build(CredentialParser).parse_args(argv)
    except CredentialArgumentError:
        refuse()
        return None
