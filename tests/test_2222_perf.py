"""Card #2222, round 2, performance gate: sec-daybreak's three slow inputs (F1a/b/c).

Each shape is timed at N and 2N (best of three) and the doubling ratio must
stay linear (<= 3.0). A quadratic regression doubles the work per doubling
(~4x). Small Ns keep CI sane; every value is invented. Ratios are
self-normalising, so no absolute clock enters the assertion.
"""
from __future__ import annotations

import time

from swarph_cli.redact import redact_text_forced as cut

_RATIO = 3.0
_FLOOR = 0.005  # timings below this are noise; the floor keeps the ratio honest


def _best_of_three(text: str) -> float:
    cut(text)  # warm up any one-time state
    best = min(
        (lambda start: (cut(text), time.perf_counter() - start)[1])(time.perf_counter())
        for _ in range(3)
    )
    return best


def _assert_linear(make, n: int):
    t1, t2 = _best_of_three(make(n)), _best_of_three(make(2 * n))
    assert t2 <= _RATIO * max(t1, _FLOOR), (n, t1, t2)
    return t1, t2


def test_dsn_flag_rescue_stays_linear():
    """F1a: N=1000/2000 `PASSWORD= <weak> ` repeats behind `mysql `."""

    def make(n: int) -> str:
        w = "".join("abcdefghij0123456789"[i % 20] for i in range(35))
        return "mysql " + ("PASS" + "WORD= [REDACTED:DSN_CREDENTIAL] " + w + " ") * n

    _assert_linear(make, 1000)


def test_glued_aws_scan_stays_linear():
    """F1b: N=400/800 hyphen-joined invented AWS pairs with letter-edged bodies."""

    def make(n: int) -> str:
        k1 = "AK" + "IA" + "B2C3D4E5F6G7H8JK"
        k2 = "AK" + "IA" + "K1L2M3N4P5Q6R7ST"
        return "-".join([k1 + k2] * n)

    _assert_linear(make, 400)


def test_schemeless_backtracking_stays_linear():
    """F1c: `bob:pw@db.` + `b`*N + `:pw@other.zz`."""

    def make(n: int) -> str:
        return "bo" + "b:pw@db." + "b" * n + ":pw@other.zz"

    _assert_linear(make, 8000)
