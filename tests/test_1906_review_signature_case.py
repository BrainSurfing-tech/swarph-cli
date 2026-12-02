"""Card #1906: only the review trailer key is case-insensitive."""
import importlib.util
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "tools" / "check_review_signature.py"
_spec = importlib.util.spec_from_file_location("review_signature_1906", _SRC)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

CONFIG = {"shared_credentials": ["shared-fixture"], "cells": ["cell-fixture"]}


def evaluate(body, login="shared-fixture"):
    review = {"user": {"login": login}, "state": "APPROVED", "body": body}
    return mod.evaluate([review], CONFIG)


@pytest.mark.parametrize("key", ["Reviewed-by", "reviewed-by", "REVIEWED-BY", "rEvIeWeD-bY"])
def test_key_case_does_not_change_roster_match(key):
    assert evaluate(f"{key}: cell-fixture")[0]


def test_name_case_stays_exact():
    ok, notes = evaluate("reviewed-by: Cell-Fixture")
    assert not ok
    assert any("not in the roster" in note for note in notes)


def test_mixed_case_trailers_are_counted_together():
    ok, notes = evaluate("Reviewed-by: cell-fixture\nREVIEWED-BY: cell-fixture")
    assert not ok
    assert any("Exactly one" in note for note in notes)


def test_crlf_and_shared_login_behavior_unchanged():
    assert evaluate("Review text\r\nrEvIeWeD-bY: cell-fixture\r\n", login="SHARED-FIXTURE")[0]
    assert not evaluate("No trailer here")[0]
    assert evaluate("No trailer here", login="single-fixture")[0]
