"""Own-inbox bulk acknowledgement. Preview and apply select from the same single snapshot."""
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from . import identity, proxy_routes
from .gateway_default import env_gateway


def mark_read_old(older_than_hours=24, dry_run=True, include_questions=False, *,
                  self_name=None, gateway=None, token_file=None):
    from .commands import mesh

    if type(older_than_hours) not in (float, int) or not older_than_hours >= 1:
        return {"error": "older_than_hours must be a finite number of at least 1"}
    if type(dry_run) is not bool or type(include_questions) is not bool:
        return {"error": "dry_run and include_questions must be booleans"}
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
    except (ValueError, OverflowError):
        return {"error": "older_than_hours is outside the supported range"}

    def checked(reply):
        status, body = reply
        if not 200 <= status < 300:
            raise RuntimeError("request refused")
        return body

    try:
        expected, _ = identity.declared(self_name, env=identity.SELF_ONLY)
        if "SWARPH_PROXY_SOCKET" in os.environ:
            from .commands.mcp_server import _proxy_inbox, _proxy_request
            who = _proxy_request("whoami", {})
            def read(peer):
                return _proxy_inbox(True)
            def post(ids):
                return _proxy_request("mesh.mark_read", {"ids": ids})
        else:
            peer = mesh._resolve_self_name(self_name)
            token = mesh._resolve_token(peer, token_file)
            base = (gateway or env_gateway()).rstrip("/")
            who = checked(mesh._http_get_json(base + "/whoami", token))
            def read(peer):
                query = urlencode({"to": peer, "unread_only": "true", "limit": 1000})
                rows = checked(mesh._http_get_json(base + "/messages?" + query, token))["messages"]
                return rows, len(rows) >= 1000
            def post(ids):
                return checked(mesh._post_json(base + "/messages/read", {"ids": ids}, token))
        peer = who.get("peer")
        if (who.get("is_root") is not False or not proxy_routes._name(peer)
                or (expected is not None and peer != expected)):
            return {"error": "bulk ack requires the caller's own authenticated peer"}
        rows, partial = read(peer)
        if not isinstance(rows, list) or len(rows) > 1000:
            raise ValueError("invalid inbox")
        ids, seen, dates = [], set(), []
        senders, kinds = Counter(), Counter()
        for row in rows:
            if not isinstance(row, dict):
                continue
            i, sender, kind = row.get("id"), row.get("from_node"), row.get("kind")
            if type(i) is not int or i <= 0:
                continue
            if i in seen:
                raise ValueError("duplicate ID in snapshot")
            seen.add(i)
            if (row.get("to_node") != peer or row.get("read_at", False) is not None
                    or row.get("channel", False) is not None or not proxy_routes._name(sender)
                    or not proxy_routes._kind(kind) or (kind == "question" and not include_questions)):
                continue
            try:
                stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                if stamp.tzinfo is None or stamp >= cutoff:
                    continue
                stamp = stamp.astimezone(timezone.utc)
            except (KeyError, AttributeError, ValueError, OverflowError):
                continue
            ids.append(i)
            dates.append(stamp)
            senders[sender] += 1
            kinds[kind] += 1
    except Exception:
        return {"error": "bulk ack could not verify the caller or read its unread inbox"}

    result = dict(dry_run=dry_run, count=len(ids), ids=ids, by_sender=dict(senders),
                  by_kind=dict(kinds), oldest=min(dates).isoformat() if dates else None,
                  newest=max(dates).isoformat() if dates else None, partial=partial)
    if partial:
        result["note"] = "page full: older unread may remain, run again"
    if not dry_run:
        marked, skipped = [], []
        result.update(marked=marked, skipped=skipped)
        for offset in range(0, len(ids), mesh._BULK_READ_MAX):
            chunk = ids[offset:offset + mesh._BULK_READ_MAX]
            try:
                reply = post(chunk)
                yes, no = reply["ids"], reply["skipped"]
                if (type(yes) is not list or type(no) is not list
                        or any(type(i) is not int for i in yes + no)
                        or sorted(yes + no) != sorted(chunk)):
                    raise ValueError("invalid receipt")
            except Exception:
                result["error"] = "batch outcome unconfirmed; stopped without retry"
                break
            marked.extend(yes)
            skipped.extend(no)
    print(f"bulk ack: eligible={len(ids)} marked={len(result.get('marked', []))} "
          f"skipped={len(result.get('skipped', []))}", file=sys.stderr)
    return result
