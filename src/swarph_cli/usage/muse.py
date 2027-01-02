"""Refresh a subscription snapshot via Muse's own CLI, never its auth files."""
import json
import os
import shutil
import site
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import parse_time
from .capacity import _regular
from .xai import _write_snapshot
import swarph_cli.proc_limit as proc_limit

TIMEOUT_SECONDS = 10


def _stamp(value):
    if type(value) is not int:
        raise ValueError
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value)
            ).isoformat().replace("+00:00", "Z")


def _record_idle(path, reason, note):
    status = "Muse idle: " + json.dumps(reason)[1:-1]
    try:
        with _regular(path, "r") as handle:
            doc = json.load(handle)
        if not isinstance(doc, dict) or not parse_time(doc.get("read_at")):
            raise ValueError
        windows = doc.get("windows")
        if not isinstance(windows, dict) or not windows:
            raise ValueError
        for entry in windows.values():
            if not isinstance(entry, dict) or type(entry.get("used_percentage")) not in (int, float):
                raise ValueError
            if not 0 <= entry["used_percentage"] <= 100 or not parse_time(entry.get("resets_at")):
                raise ValueError
        # An idle notice is not a reading: quota age still belongs to read_at.
        doc.update(note=note, note_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    except FileNotFoundError:
        return status
    except (OSError, ValueError, OverflowError, RecursionError):
        return status + "; unusable prior snapshot left untouched"
    try:
        _write_snapshot(path, doc)
    except (OSError, ValueError):
        return status + "; snapshot write failed"
    return status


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
        run = proc_limit.call(subprocess.run, [binary, "usage", "--json"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=TIMEOUT_SECONDS, check=True, role="command", site="muse.66")
    except subprocess.TimeoutExpired:
        return "Muse timed out; kept prior reading"
    except (OSError, subprocess.CalledProcessError):
        return "Muse command failed; kept prior reading"
    try:
        data = json.loads(run.stdout)
        if type(data["schemaVersion"]) is not int or data["schemaVersion"] != 1:
            return "unsupported Muse schemaVersion; kept prior reading"
        a = data["allowance"]
        notes = []
        for key in ("hint", "reason"):
            if data.get(key) is not None:
                if not isinstance(data[key], str):
                    raise ValueError
                notes.append(key + ": " + json.dumps(data[key]))
        if a is None:
            reason = data.get("reason")
            if not reason or not reason.strip():
                raise ValueError
            return _record_idle(directory / "muse.json", reason, "; ".join(notes))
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


#: refresh() outcomes the sync path treats as a successful acquisition.
#: Everything else (timeout, command failure, unparseable allowance,
#: missing fields, snapshot write failures, corrupt-prior leftovers)
#: is a failed acquisition: sync returns rc 1 and commits no generation.
#: Case enumeration from the code above:
#: - "wrote muse.json": fresh reading acquired.
#: - "Muse skipped (binary not found)": genuinely absent source (Muse not
#:   configured); missing evidence, still a success.
#: - "Muse idle: <reason>": the CLI ran and reported an idle subscription
#:   (no current allowance). With no prior reading there is nothing to
#:   keep; the bundle records muse.json absent — missing evidence, still
#:   a success. The two suffixed variants below are failures, not idle:
#:   "; unusable prior snapshot left untouched" (the prior file is corrupt
#:   and the idle note could not be attached) and "; snapshot write failed"
#:   (the annotation write itself failed).
def refresh_failed(result: str) -> bool:
    """Sync-path classification of a refresh() outcome string."""
    if result in ("wrote muse.json", "Muse skipped (binary not found)"):
        return False
    if result.startswith("Muse idle:"):
        return result.endswith(("unusable prior snapshot left untouched",
                                "snapshot write failed"))
    return True
