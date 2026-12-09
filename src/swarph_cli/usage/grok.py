"""Store allowlisted quota fields from the subscription owner's billing response."""

import json
import math
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from .xai import _MAX_BODY, _write_snapshot


def _label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_ .-]{0,79}", value):
        raise ValueError
    return value


def _time(value):
    if not isinstance(value, str) or datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() is None:
        raise ValueError
    return value


def _utc(value):
    return datetime.fromisoformat(_time(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def _percent(value):
    if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 100:
        raise ValueError
    return value


def _usd(amount):
    cents = amount["val"]
    if type(cents) is not int:
        raise ValueError
    return cents / 100


def _windows(config):
    if "billingPeriodStart" in config:
        _time(config["billingPeriodStart"])
    if "currentPeriod" in config:
        period = config["currentPeriod"]
        _label(period["type"])
        _time(period["start"])
        _time(period["end"])
    if "isUnifiedBillingUser" in config and type(config["isUnifiedBillingUser"]) is not bool:
        raise ValueError
    if "topUpMethod" in config:
        _label(config["topUpMethod"])
    additional = config["additionalUsageLimit"]
    products = config["productUsage"]
    if not isinstance(products, list) or type(additional["reached"]) is not bool:
        raise ValueError
    return {
        "weekly": {"used_percentage": _percent(config["creditUsagePercent"]),
                   "resets_at": _utc(config["billingPeriodEnd"]).isoformat().replace("+00:00", "Z"),
                   "products": [{"product": _label(p["product"]),
                                 "usagePercent": _percent(p["usagePercent"])} for p in products]},
        "additional": {"limit_usd": _usd(additional["limit"]), "spent_usd": _usd(additional["spent"]),
                       "reached": additional["reached"], "state": _label(additional["state"]),
                       "resets_at": _utc(additional["resetsAt"]).isoformat().replace("+00:00", "Z")},
        "balance": {"balance_usd": _usd(config["prepaidBalance"])},
    }


def _safe_object(pairs):
    obj = {}
    for name, value in pairs:
        if name.casefold() in {"key", "token", "access_token", "refresh_token", "user_id"} or name in obj:
            raise ValueError
        obj[name] = value
    return obj


def _read_file(path):
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BODY:
            raise ValueError
        data = stream.read(_MAX_BODY + 1)
    if len(data) > _MAX_BODY:
        raise ValueError
    return json.loads(data, object_pairs_hook=_safe_object)


def ingest(directory, export_file=None):
    directory = Path(directory)
    source = (Path(export_file).expanduser() if export_file
              else directory.parent / "usage-export" / "grok-billing.json")
    target = directory / "grok.json"
    if os.path.abspath(source) == os.path.abspath(target):
        raise ValueError
    doc = _read_file(source)
    read_at = _time(doc["read_at"])
    error = "error" in doc
    if error and not isinstance(doc["error"], str):
        raise ValueError
    windows = _windows(doc["config"]) if not error or "config" in doc else {}
    try:
        prior = _read_file(target)
    except FileNotFoundError:
        prior = {"read_at": None, "windows": {}}
    source_time = _utc(read_at)
    last_event = prior.get("event_at") or prior["read_at"]
    if last_event and source_time < _utc(last_event):
        return
    _write_snapshot(target, {"provider": "grok", "event_at": read_at,
                             "read_at": prior["read_at"] if error else read_at,
                             "reason": "producer error" if error else None,
                             "windows": prior["windows"] if error else windows})
