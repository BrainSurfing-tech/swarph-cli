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
_HOST = "management-api.x.ai"
_TIMEOUT = 10
_MAX_BODY = 2 * 1024 * 1024
_TEAM = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_RUNS = "xai-runs.jsonl"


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
    if type(value) not in (int, Decimal, float) or not math.isfinite(float(value)) or value < 0:
        raise ValueError("invalid USD amount")
    return Decimal(str(value)) if isinstance(value, float) else Decimal(value)


def _utc_windows(now):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    next_month = (month + timedelta(days=32)).replace(day=1)
    return day, month, next_month


def _spend(team_id, key, day, month, cutoff):
    if cutoff == month:
        return 0, 0
    payload = {"analyticsRequest": {
        "timeRange": {"startTime": month.strftime("%Y-%m-%d %H:%M:%S"),
                      "endTime": cutoff.strftime("%Y-%m-%d %H:%M:%S"), "timezone": "Etc/GMT"},
        "timeUnit": "TIME_UNIT_DAY", "values": [{"name": "usd", "aggregation": "AGGREGATION_SUM"}],
        "groupBy": [], "filters": [],
    }}
    data = _billing_request(team_id, "usage", key, payload)
    series = data["timeSeries"]
    if data.get("limitReached", False) is not False or not isinstance(series, list) or len(series) > 1:
        raise ValueError("invalid or incomplete xAI usage series")
    buckets = {}
    if series:
        for point in series[0]["dataPoints"]:
            stamp = parse_time(point["timestamp"])
            if (stamp is None or not month <= stamp < cutoff or stamp in buckets
                    or stamp != stamp.replace(hour=0, minute=0, second=0, microsecond=0)):
                raise ValueError("invalid xAI usage bucket")
            value, = point["values"]
            buckets[stamp] = _money(value)
    return float(buckets.get(day, 0)), float(_money(sum(buckets.values())))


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
        remaining = _balance(team_id, key)
        _write_snapshot(usage_dir / "xai.json", {
            "provider": PROVIDER, "source": "xai management api", "read_at": _iso_z(cutoff),
            "balance": {"remaining_usd": remaining},
            "windows": {
                "day": {"spend_usd": day_spend},
                "month": {"spend_usd": month_spend, "resets_at": _iso_z(next_month)},
            },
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


def _attributed(path, month, day, cutoff):
    month_total = day_total = Decimal(0)
    try:
        with os.fdopen(_private_fd(path, os.O_RDONLY), encoding="utf-8") as handle:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_SH)
            for line in handle:
                report = json.loads(line, parse_float=Decimal)
                stamp = parse_time(report["timestamp"])
                if stamp is None or report["provider"] != PROVIDER:
                    raise ValueError("invalid xAI run")
                if month <= stamp < cutoff:
                    cost = _money(report["cost_usd"])
                    month_total += cost
                    if stamp >= day:
                        day_total += cost
        return _money(day_total), _money(month_total)
    except FileNotFoundError:
        return day_total, month_total
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return None, None


def spend_windows(usage_dir, document):
    """Metered truth and local attribution, comparable as of the same instant."""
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
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return {}
    observed = _attributed(usage_dir / _RUNS, month, day, cutoff)
    rows = {}
    for window, cost, attributed in zip(("day", "month"), truth, observed):
        gap = None if attributed is None else cost - attributed
        rows[window] = {
            "spend_usd": float(cost),
            "remaining_usd": remaining,
            "attributed_usd": None if attributed is None else float(attributed),
            "unattributed_usd": None if gap is None else float(gap),
            "unattributed_flag": (window == "day" and gap is not None
                                  and gap > max(Decimal(1), cost * Decimal("0.20"))),
        }
    return rows
