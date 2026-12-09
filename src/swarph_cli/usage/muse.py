"""Refresh a subscription snapshot via Muse's own CLI, never its auth files."""
import json
import os
import shutil
import site
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .xai import _write_snapshot

TIMEOUT_SECONDS = 10


def _stamp(value):
    if type(value) is not int:
        raise ValueError
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value)
            ).isoformat().replace("+00:00", "Z")


def refresh(directory):
    binary = shutil.which("muse")
    if not binary and (userbase := site.getuserbase()):
        # Cron need not have the Python user bin on PATH.
        try:
            user_bin = Path(userbase).resolve(strict=True) / "bin"
            candidate = (user_bin / "muse").resolve(strict=True)
            if candidate.is_relative_to(user_bin) and candidate.is_file() and os.access(candidate, os.X_OK):
                binary = str(candidate)
        except (OSError, RuntimeError):
            pass
    if not binary:
        return "Muse skipped (binary not found)"
    try:
        run = subprocess.run([binary, "usage", "--json"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=TIMEOUT_SECONDS, check=True)
    except subprocess.TimeoutExpired:
        return "Muse timed out; kept prior reading"
    except (OSError, subprocess.CalledProcessError):
        return "Muse command failed; kept prior reading"
    try:
        data = json.loads(run.stdout)
        if type(data["schemaVersion"]) is not int or data["schemaVersion"] != 1:
            return "unsupported Muse schemaVersion; kept prior reading"
        a = data["allowance"]
        if not all(isinstance(a[k], str) and a[k].strip() for k in ("tier", "source")):
            raise ValueError
        doc = {"provider": "muse", "tier": a["tier"], "source": "muse usage --json",
               "read_at": _stamp(a["asOfMs"]), "windows": {}}
        for name, key in (("5h", "window"), ("week", "weekly")):
            entry = a[key]
            pct = entry["usedPercent"]
            if type(pct) not in (int, float) or not 0 <= pct <= 100:
                raise ValueError
            doc["windows"][name] = {"used_percentage": pct, "resets_at": _stamp(entry["resetsAtMs"])}
        notes = []
        for key in ("hint", "reason"):
            if data.get(key) is not None:
                if not isinstance(data[key], str):
                    raise ValueError
                notes.append(key + ": " + json.dumps(data[key]))
        if notes:
            doc["note"] = "; ".join(notes)
    except KeyError as exc:
        return f"missing Muse field {exc.args[0]}; kept prior reading"
    except (ValueError, TypeError, OverflowError, RecursionError):
        return "invalid Muse allowance; kept prior reading"
    try:
        _write_snapshot(directory / "muse.json", doc)
    except OSError:
        return "Muse snapshot write failed"
    return "wrote muse.json"
