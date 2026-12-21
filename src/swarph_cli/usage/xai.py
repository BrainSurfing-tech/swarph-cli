"""Read accounted xAI API spend using only the two Billing read routes."""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import stat
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from swarph_cli.scrub import scrub_text
from swarph_cli.usage import _iso_z, parse_time

PROVIDER = "xai-api"
_ZERO_KEY = "00000000-0000-0000-0000-000000000000"
_HOST = "management-api.x.ai"
_TIMEOUT = 10
_MAX_BODY = 2 * 1024 * 1024
_TEAM = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_RUNS = "xai-runs.jsonl"
_KEY_MAP = "xai-key-map.json"
_TOP_KEYS = 10


class XaiError(ValueError):
    """Fixed diagnostic only; no credential, provider reason, or raw response."""


def _private_fd(path, flags):
    if os.name != "posix":
        raise XaiError("private xAI files require POSIX ownership and permissions")
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise XaiError("xAI file must be regular, owned by the running user, and mode 0600")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_key(path):
    try:
        with os.fdopen(_private_fd(path, os.O_RDONLY), "rb") as stream:
            data = stream.read(1025)
        key = data.removesuffix(b"\n").removesuffix(b"\r")
        if len(data) > 1024 or not re.fullmatch(rb"[A-Za-z0-9_-]+", key):
            raise XaiError("invalid xAI key file")
        return key.decode("ascii")
    except OSError:
        raise XaiError("cannot read the private xAI key file") from None


def _billing_request(team_id, route, key, payload=None):
    # http.client follows neither redirects nor environment proxy settings.
    conn = http.client.HTTPSConnection(_HOST, timeout=_TIMEOUT)
    try:
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        conn.request("GET" if body is None else "POST",
                     f"/v1/billing/teams/{team_id}/{route}", body=body, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise XaiError(f"xAI billing returned HTTP {response.status}")
        raw = response.read(_MAX_BODY + 1)
        if len(raw) > _MAX_BODY:
            raise XaiError("xAI billing response too large")
        return json.loads(raw, parse_float=Decimal)
    except XaiError:
        raise
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        raise XaiError("xAI billing request or response failed") from None
    finally:
        conn.close()


def _money(value):
    # Card #2126 A6: a huge int (10**400) overflowing float() is an
    # invalid amount (ValueError), never an unhandled OverflowError.
    if type(value) not in (int, Decimal, float):
        raise ValueError("invalid USD amount")
    try:
        number = float(value)
    except (OverflowError, ValueError, ArithmeticError):
        raise ValueError("invalid USD amount") from None
    if not math.isfinite(number) or value < 0:
        raise ValueError("invalid USD amount")
    return Decimal(str(value)) if isinstance(value, float) else Decimal(value)


def _utc_windows(now):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    next_month = (month + timedelta(days=32)).replace(day=1)
    return day, month, next_month


def _usage_series(team_id, key, month, cutoff, group_by):
    payload = {"analyticsRequest": {
        "timeRange": {"startTime": month.strftime("%Y-%m-%d %H:%M:%S"),
                      "endTime": cutoff.strftime("%Y-%m-%d %H:%M:%S"), "timezone": "Etc/GMT"},
        "timeUnit": "TIME_UNIT_DAY", "values": [{"name": "usd", "aggregation": "AGGREGATION_SUM"}],
        "groupBy": group_by, "filters": [],
    }}
    data = _billing_request(team_id, "usage", key, payload)
    series = data["timeSeries"]
    if data.get("limitReached", False) is not False or not isinstance(series, list):
        raise ValueError("invalid or incomplete xAI usage series")
    return series


def _bucket_spend(series, day, month, cutoff):
    buckets = {}
    for point in series["dataPoints"]:
        stamp = parse_time(point["timestamp"])
        if (stamp is None or not month <= stamp < cutoff or stamp in buckets
                or stamp != stamp.replace(hour=0, minute=0, second=0, microsecond=0)):
            raise ValueError("invalid xAI usage bucket")
        value, = point["values"]
        buckets[stamp] = _money(value)
    return _money(buckets.get(day, 0)), _money(sum(buckets.values()))


def _spend(team_id, key, day, month, cutoff):
    if cutoff == month:
        return Decimal(0), Decimal(0)
    series = _usage_series(team_id, key, month, cutoff, [])
    if len(series) > 1:
        raise ValueError("invalid account usage series")
    return _bucket_spend(series[0], day, month, cutoff) if series else (Decimal(0), Decimal(0))


def _spend_by_key(team_id, key, day, month, cutoff):
    """Billing usage reference: groupBy api_key_id, sum usd, daily buckets.

    Keep the account query separate; group labels and all extra fields are
    untrusted provider text and never persisted. Missing key attribution
    contributes only to the account total, not a fabricated key ID.
    """
    if cutoff == month:
        return {}
    by_key = {}
    for series in _usage_series(team_id, key, month, cutoff, ["api_key_id"]):
        group = series["group"]
        if not isinstance(group, list) or len(group) != 1:
            raise ValueError("invalid xAI key group")
        key_id = group[0]
        amounts = _bucket_spend(series, day, month, cutoff)
        if key_id is None or key_id == "":
            continue
        if (not isinstance(key_id, str) or not _TEAM.fullmatch(key_id)
                or key_id.casefold() == key.casefold()):
            raise ValueError("invalid xAI key identifier")
        key_id = key_id.lower()
        if key_id in by_key:
            raise ValueError("duplicate xAI key group")
        by_key[key_id] = amounts
    return by_key


def _balance(team_id, key):
    total = _billing_request(team_id, "prepaid/balance", key)["total"]
    if total is None:
        return None
    val = total["val"]
    if not isinstance(val, str) or not re.fullmatch(r"-?[0-9]+", val):
        raise ValueError("invalid xAI prepaid balance")
    cents = int(val)
    # The prepaid ledger represents credits as negative USD cents.
    return float(_money(max(0, -cents)) / 100)


def _write_snapshot(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".xai-", delete=False) as handle:
            tmp = handle.name
            json.dump(payload, handle, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def read_xai(usage_dir, team_id, key_file, now):
    if not team_id or not _TEAM.fullmatch(team_id) or not key_file:
        raise XaiError("read-xai requires --team-id (team UUID) and --key-file")
    key = _read_key(key_file)
    cutoff = now.replace(microsecond=0)
    day, month, next_month = _utc_windows(cutoff)
    try:
        day_spend, month_spend = _spend(team_id, key, day, month, cutoff)
        by_key = _spend_by_key(team_id, key, day, month, cutoff)
        # Separate reads can see delayed provider ledger updates. A partial
        # or inconsistent attribution must not replace the last snapshot.
        if (sum(v[0] for v in by_key.values()) > day_spend
                or sum(v[1] for v in by_key.values()) > month_spend):
            raise ValueError("inconsistent xAI key spend")
        remaining = _balance(team_id, key)
        balance = {"remaining_usd": remaining}
        previous = _previous_remaining(usage_dir / "xai.json")
        if previous is not None:
            balance["previous_remaining_usd"] = previous
        _write_snapshot(usage_dir / "xai.json", {
            "provider": PROVIDER, "source": "xai management api", "read_at": _iso_z(cutoff),
            "balance": balance,
            "windows": {
                "day": {"spend_usd": float(day_spend)},
                "month": {"spend_usd": float(month_spend), "resets_at": _iso_z(next_month)},
            },
            "by_key": {key_id: {"day_usd": float(amounts[0]), "month_usd": float(amounts[1])}
                       for key_id, amounts in sorted(by_key.items())},
        })
    except XaiError:
        raise
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError, OSError):
        raise XaiError("invalid xAI billing data or unable to write snapshot") from None


def report_run(usage_dir, provider, cell, model, input_tokens, output_tokens, cost, now):
    if provider != PROVIDER or not all(
        name and _IDENTIFIER.fullmatch(name) and scrub_text(name) == name for name in (cell, model)
    ):
        raise XaiError("report-run requires xai-api and non-secret cell and model identifiers")
    if input_tokens is None or output_tokens is None or min(input_tokens, output_tokens) < 0:
        raise XaiError("report-run requires non-negative input and output token counts")
    try:
        if cost is None or len(cost) > 64:
            raise ValueError
        amount = float(_money(Decimal(cost)))
    except (ValueError, ArithmeticError):
        raise XaiError("report-run requires a finite non-negative USD cost") from None
    try:
        usage_dir.mkdir(parents=True, exist_ok=True)
        # Import only on the POSIX write path; normal usage remains portable.
        with os.fdopen(_private_fd(usage_dir / _RUNS, os.O_APPEND | os.O_WRONLY | os.O_CREAT),
                       "a", encoding="utf-8") as handle:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.write(json.dumps({
                "provider": PROVIDER, "timestamp": _iso_z(now), "cell": cell, "model": model,
                "input_tokens": input_tokens, "output_tokens": output_tokens, "cost_usd": amount,
            }, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except XaiError:
        raise
    except (OSError, ValueError):
        raise XaiError("cannot append the private xAI run ledger") from None


def _dup_key_map_hook(pairs):
    """Duplicate-key rejection for the key map (card #2126 A7)."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r}")
        obj[key] = value
    return obj


def _validate_key_mapping(mapping, cells):
    """Shape rules for the key->cell attribution map; None when invalid.

    Shared by the disk reader below and the card #2126 staged (in-memory)
    path: an invalid map means unattributed spend, never an error.
    """
    if not isinstance(mapping, dict):
        return None
    result = {}
    for key_id, cell in mapping.items():
        if (not _TEAM.fullmatch(key_id) or not isinstance(cell, str)
                or cell not in cells or scrub_text(cell) != cell
                or key_id.lower() in result):
            return None
        result[key_id.lower()] = cell
    return result


def read_key_map(path, cells):
    """Bounded private key-map read shared by show and staging.

    Card #2126 finding A: the disk/show path (via ``_key_map`` below)
    and the sync staging path (``generation.stage_inputs``) MUST call
    this one function, so oversize and wrong-mode (e.g. 0644)
    key maps classify EXACTLY as show does — attribution unavailable,
    never absent. Returns ``(state, raw, parsed)`` where state is one
    of ``"absent"`` (no file: unattributed-everything baseline),
    ``"present"`` (raw bytes + validated mapping), ``"invalid"``
    (oversize, unparseable, or shape-violating: attribution
    unavailable), or ``"unreadable"`` (present but not privately
    readable, e.g. mode 000: attribution unavailable, never absent).
    """
    try:
        with os.fdopen(_private_fd(path, os.O_RDONLY), "rb") as handle:
            raw = handle.read(_MAX_BODY + 1)
    except FileNotFoundError:
        return ("absent", None, None)
    except (OSError, XaiError):
        return ("unreadable", None, None)
    if len(raw) > _MAX_BODY:
        # Oversize: no bytes are returned (the verdict alone drives
        # the unattributed rows; binding megabytes is not evidence).
        return ("invalid", None, None)
    try:
        # Card #2126 A7: duplicate keys are rejected BEFORE
        # canonicalizing — a duplicate-UUID map is invalid state, never
        # last-wins present-with-attribution. (The mapping-shape check
        # below still guards case-variant dupes the parser cannot see.)
        parsed = json.loads(raw, object_pairs_hook=_dup_key_map_hook)
    except (ValueError, TypeError, RecursionError):
        return ("invalid", raw, None)
    if _validate_key_mapping(parsed, cells) is None:
        return ("invalid", raw, None)
    return ("present", raw, parsed)


def _key_map(path, cells):
    """Operator-owned data, not a source of credentials or arbitrary display text."""
    state, _raw, parsed = read_key_map(path, cells)
    if state == "absent":
        return {}
    if state == "present":
        return parsed
    return None


def _key_rows(document):
    raw = document.get("by_key")
    if not isinstance(raw, dict):
        return None  # Legacy snapshot; do not substitute self-reports.
    result = {}
    try:
        for key_id, amounts in raw.items():
            if not _TEAM.fullmatch(key_id) or key_id.lower() in result:
                return None
            day, month = _money(amounts["day_usd"]), _money(amounts["month_usd"])
            if month < day:
                return None
            result[key_id.lower()] = (day, month)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    return result


def _previous_remaining(path):
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        balance = document["balance"]["remaining_usd"]
        if balance is None:
            return None
        return float(_money(balance))
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return None


def _charged(document, remaining):
    """Money charged: invoice lines when present, otherwise a prepaid-balance drop.

    Charged is the balance change between the last two reads, and a top-up hides it.
    The billing usage sum is list-price consumption, not a charge.
    """
    try:
        invoices = document.get("invoices")
        if isinstance(invoices, list) and invoices:
            return sum((_money(item["usd"]) for item in invoices), Decimal(0))
        previous = None
        balance = document.get("balance")
        if isinstance(balance, dict):
            previous = balance.get("previous_remaining_usd")
        if previous is None or remaining is None:
            return Decimal(0)
        drop = _money(previous) - _money(remaining)
        return drop if drop > 0 else Decimal(0)
    except (TypeError, ValueError, KeyError, ArithmeticError):
        return Decimal(0)


#: Sentinel for spend_windows: read the key map from disk (historic path).
_READ_KEY_MAP_FROM_DISK = object()


def spend_windows(usage_dir, document, cells=(), *, key_map=_READ_KEY_MAP_FROM_DISK):
    """Usage value from the billing sum, minus keys mapped to cells.

    Charged is the balance change between the last two reads, and a top-up hides it.
    The all-zero key is subscription or CLI usage, not an unattributed caller.

    ``key_map`` selects the attribution-map source: the default reads
    ``xai-key-map.json`` from ``usage_dir`` (disk mode). Card #2126 staged
    (in-memory) callers pass ``(state, parsed)`` where state is "absent"
    (map file missing -> unattributed-everything baseline ``{}``),
    "invalid" (shape-violating or oversize -> None, unattributed),
    "unreadable" (present but unreadable, e.g. mode-000 -> None,
    unattributed, exactly like the disk mode that cannot read it), or
    "present" (``parsed`` shape-validated against ``cells`` here, so the
    same rules bind both modes).
    """
    cutoff = parse_time(document.get("read_at"))
    if cutoff is None:
        return {}
    day, month, next_month = _utc_windows(cutoff)
    try:
        windows = document["windows"]
        truth = [_money(windows[name]["spend_usd"]) for name in ("day", "month")]
        if parse_time(windows["month"]["resets_at"]) != next_month or truth[1] < truth[0]:
            return {}
        balance = document["balance"]["remaining_usd"]
        remaining = None if balance is None else float(_money(balance))
        charged = _charged(document, remaining)
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return {}
    by_key = _key_rows(document)
    if by_key is not None and any(
        sum(v[index] for v in by_key.values()) > cost for index, cost in enumerate(truth)
    ):
        by_key = None
    if by_key is None:
        mapping = None
    elif key_map is _READ_KEY_MAP_FROM_DISK:
        mapping = _key_map(usage_dir / _KEY_MAP, cells)
    else:
        state, parsed = key_map
        if state == "absent":
            mapping = {}
        elif state in ("invalid", "unreadable"):
            mapping = None
        else:
            mapping = _validate_key_mapping(parsed, cells)
    rows = {}
    for index, (window, cost) in enumerate(zip(("day", "month"), truth)):
        attributed = (None if by_key is None or mapping is None else
                      sum((v[index] for key_id, v in by_key.items() if key_id in mapping), Decimal(0)))
        zero = Decimal(0) if by_key is None or mapping is None else sum(
            (v[index] for key_id, v in by_key.items()
             if key_id == _ZERO_KEY and key_id not in mapping), Decimal(0))
        gap = None if attributed is None else cost - attributed - zero
        base = cost - zero
        key_spend = [] if by_key is None else [
            {"key_id": key_id, "cell": (mapping or {}).get(key_id), "spend_usd": float(amounts[index])}
            for key_id, amounts in sorted(by_key.items(), key=lambda kv: (-kv[1][index], kv[0]))[:_TOP_KEYS]
        ]
        rows[window] = {
            "usage_value_usd": float(cost),
            "spend_usd": float(charged),
            "remaining_usd": remaining,
            "attributed_usd": None if attributed is None else float(attributed),
            "unattributed_usd": None if gap is None else float(gap),
            "unattributed_flag": (window == "day" and gap is not None
                                  and gap > max(Decimal(1), base * Decimal("0.20"))),
            "top_keys": key_spend,
            "key_attribution_available": by_key is not None and mapping is not None,
        }
    return rows
