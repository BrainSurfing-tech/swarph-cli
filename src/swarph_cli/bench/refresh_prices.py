#!/usr/bin/env python3
# PORTED-FROM: hedge-fund-mcp:scripts/refresh_llm_prices.py@a7e3f69 (synced 2026-08-11)
# Machine-checkable provenance, verified IN_SYNC against origin/main by
# proven.packs.port_link. The prose claim below is correct but unverifiable; this line is
# the same claim with a ref attached, so when the omega source advances, the port owed
# becomes a VERDICT instead of a surprise found by diffing two files by hand.
"""Refresh swarph-bench's LLM LIST-price base from the maintained LiteLLM
repo — LIFTED from the reference lab's already-tested
``scripts/refresh_llm_prices.py`` (adapted cache path only).

Fetches BerriAI/litellm ``model_prices_and_context_window.json``, extracts
``{normalized_model: {in, out}}`` in $/Mtok, sanity-guards against the prior
cache (reject >3x deltas = bad upstream edit), and writes the local price
cache atomically. :mod:`swarph_cli.bench.prices` reads it as the price base.

TODO: wire this behind a weekly cron / a `swarph bench refresh-prices` verb
the way the reference lab does (``0 6 * * 1 ... refresh_llm_prices.py``) —
not wired to any scheduler in this PR, just the ported fetch+guard logic.

Network call — never exercised in the offline test suite (mocked or skipped).
Read-only wrt the rest of swarph-cli: only ever writes the price cache.

``SWARPH_BENCH_PRICE_URL`` overrides the source URL. Only the ``https``,
``http`` and ``file`` schemes are accepted (card #1250). ``load()`` passes a
5s timeout; this CLI keeps 30s.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

def _cache_path() -> str:
    """Read at call time so a monkeypatch of prices._CACHE_PATH is honored,
    and so a refresh never keeps an import-time path inside the package."""
    from .prices import _CACHE_PATH
    return _CACHE_PATH

LITELLM_URL = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
               "model_prices_and_context_window.json")
GUARD_RATIO = 3.0  # reject a new price >3x or <1/3x the prior cached value
# The CLI's own fetch. load() passes prices.LOAD_FETCH_TIMEOUT_S instead.
CLI_FETCH_TIMEOUT_S = 30
_ALLOWED_SOURCE_SCHEMES = frozenset({"https", "http", "file"})


def price_source_url() -> str:
    """The JSON URL ``fetch`` reads.

    ``SWARPH_BENCH_PRICE_URL`` overrides ``LITELLM_URL``. Schemes other than
    https, http and file are refused.
    """
    raw = (os.environ.get("SWARPH_BENCH_PRICE_URL") or LITELLM_URL).strip()
    scheme = urllib.parse.urlparse(raw).scheme.lower()
    if scheme not in _ALLOWED_SOURCE_SCHEMES:
        raise ValueError(
            f"SWARPH_BENCH_PRICE_URL scheme {scheme!r} is not allowed "
            "(https, http, file)")
    return raw


def _norm(key: str) -> str:
    return key.split("/")[-1].strip().lower()


class PriceUnavailable(Exception):
    """The price source answered, and the answer was not a price table.

    ``outcome`` is the refusal from the one gateway function. ``str(self)``
    is our words, never the body, a header, or a Location.
    """

    def __init__(self, outcome: object):
        super().__init__("the price source did not answer")
        self.outcome = outcome


def fetch(timeout: float = CLI_FETCH_TIMEOUT_S) -> dict:
    from swarph_cli.operator import api as operator_api

    url = price_source_url()
    result = operator_api.request_json("GET", url, "", timeout=timeout)
    if isinstance(result, operator_api._Unreachable):
        detail = result.get("detail")
        raise urllib.error.URLError(
            detail if isinstance(detail, str) else "cannot be reached")
    if isinstance(result, operator_api._Refusal):
        raise PriceUnavailable(result)
    if not isinstance(result, dict):
        raise PriceUnavailable(
            operator_api._refusal(200, None, "", unusable=True))
    d = result
    out: dict[str, dict] = {}
    for key, v in d.items():
        if not isinstance(v, dict):
            continue
        ic, oc = v.get("input_cost_per_token"), v.get("output_cost_per_token")
        if ic is None or oc is None:
            continue
        name = _norm(key)
        # prefer the first (bare) key seen; don't let a vertex_ai/ dup overwrite
        out.setdefault(name, {"in": round(ic * 1_000_000, 6),
                              "out": round(oc * 1_000_000, 6)})
    return out


def load_prior() -> dict:
    try:
        with open(_cache_path()) as f:
            return (json.load(f) or {}).get("prices", {}) or {}
    except Exception:
        return {}


def guard(fresh: dict, prior: dict) -> tuple[dict, list]:
    """Adopt fresh prices except where a value swings >GUARD_RATIO vs prior
    (keep prior, flag). New models (absent from prior) are adopted."""
    merged, flagged = {}, []
    for m, p in fresh.items():
        old = prior.get(m)
        if old:
            for field in ("in", "out"):
                a, b = p.get(field, 0), old.get(field, 0)
                if b > 0 and (a / b > GUARD_RATIO or (a > 0 and b / a > GUARD_RATIO)):
                    flagged.append(f"{m}.{field}: {b} -> {a} (>{GUARD_RATIO}x, kept prior)")
                    p = dict(p); p[field] = b
        merged[m] = p
    # keep any prior-only models the fresh set dropped (don't lose coverage)
    for m, p in prior.items():
        merged.setdefault(m, p)
    return merged, flagged


def _say_price(url: str, problem: object) -> None:
    """One line for a price source that gave no table. No server text."""
    from swarph_cli.operator import api as operator_api

    if isinstance(problem, operator_api._Refusal):
        shown = operator_api.present(problem, url, fallback="the price source")
        if not shown:
            print(
                "swarph bench prices: the price source did not answer",
                file=sys.stderr,
            )
            return
        for stream, line in shown:
            if stream == "stdout":
                operator_api.write_line(line)
            else:
                print("swarph bench prices: " + line, file=sys.stderr)
        return
    if isinstance(problem, urllib.error.URLError):
        from swarph_cli.operator.api import asked_clause, client_reason
        print(
            "swarph bench prices: " + asked_clause(
                url, client_reason(problem), fallback="the price source",
            ),
            file=sys.stderr,
        )
        return
    print(
        "swarph bench prices: the price source did not answer",
        file=sys.stderr,
    )


def main() -> int:
    try:
        url = price_source_url()
    except ValueError:
        print(
            "swarph bench prices: the price source is not a usable address",
            file=sys.stderr,
        )
        return 1
    try:
        fresh = fetch()
    except urllib.error.URLError as e:
        _say_price(url, e)
        return 1
    except PriceUnavailable as e:
        _say_price(url, e.outcome)
        return 1
    except (http.client.HTTPException, OSError) as e:
        _say_price(url, urllib.error.URLError(e))
        return 1
    except Exception:
        print(
            "swarph bench prices: the price source did not answer",
            file=sys.stderr,
        )
        return 1
    if not fresh:
        print("refresh_prices: empty fetch — cache unchanged", file=sys.stderr)
        return 1
    prior = load_prior()
    merged, flagged = guard(fresh, prior)
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(),
               "source": "BerriAI/litellm model_prices_and_context_window.json",
               "count": len(merged), "prices": merged}
    dest = _cache_path()
    pkg = os.path.dirname(os.path.abspath(os.path.join(os.path.dirname(__file__), "prices.py")))
    if os.path.abspath(dest).startswith(pkg + os.sep):
        print(f"refresh_prices: refusing to write into the package tree ({dest})",
              file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
    os.replace(tmp, dest)
    print(f"refresh_prices: {len(merged)} models cached "
          f"({len(fresh)} fetched, {len(merged) - len(fresh)} prior-only kept). "
          f"{len(flagged)} guarded.")
    for f in flagged:
        print(f"  GUARD: {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
