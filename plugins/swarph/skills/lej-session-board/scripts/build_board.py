#!/usr/bin/env python3
"""Build LEJ Session Board JSON from a ListAgents listing and commander rows.

Does not send, and does not publish. A caller that wants the page copies
assets/board-template.html and replaces the board-data JSON.
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

_SELF = re.compile(r"^This session is (\S+) \[([0-9a-f]{6})\]")
_NAME = re.compile(r"^(.+) \[([0-9a-f]{6})\]$")


def parse_listing(text: str) -> tuple[dict, list[dict]]:
    """Return (manager, peers) from a ListAgents listing."""
    manager = {"name": "", "id": ""}
    peers = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        self_m = _SELF.match(line)
        if self_m:
            manager = {"name": self_m.group(1), "id": self_m.group(2)}
            continue
        if " · " not in line:
            continue
        parts = [p.strip() for p in line.split(" · ")]
        name_m = _NAME.match(parts[0])
        if not name_m or len(parts) < 3:
            continue
        status = parts[2]
        if status not in ("idle", "busy", "offline", "shell"):
            continue
        peers.append({
            "name": name_m.group(1),
            "id": name_m.group(2),
            "kind": parts[1],
            "status": status,
            "detail": " · ".join(parts[3:]),
        })
    return manager, peers


def _bucket(peer: dict, waiting: bool) -> str:
    if peer["status"] == "offline":
        return "stale"
    if waiting:
        return "needs_followup"
    return "in_progress"


# Whole words only. "deployment" is not a deploy, and "redeploy" is its own word.
_IN_SESSION = re.compile(r"hard[- ]gate|\bredeploy\b|\bdeploy\b", re.IGNORECASE)
_ANSWER = re.compile(r"(?m)^Re: (.+)$")


def _in_session(row: dict) -> bool:
    """A deploy or hard-gate named in the accept is answered inside that session.

    An accept that starts ``[commander][in-session]`` is in-session even when
    those words are absent. The keyword fallback stays.
    """
    accept = row.get("accept") or ""
    if accept.startswith("[commander][in-session]"):
        return True
    return _IN_SESSION.search(accept) is not None


# card #291 ruling_1157 (1): tap-closable commander rows (holder commander,
# step build or step-less) with a binary title render as yes/no with the
# FIXED mapping yes=pass, no=fail. Every other option is display-only
# (outcome None) and closes nothing — no prose option closes PASS by
# default. card #1197: a choice title renders its choices instead (below).
_TAP_YES = {"label": "Yes", "text": "yes", "rec": True, "outcome": "pass"}
_TAP_NO = {"label": "No", "text": "no", "rec": False, "outcome": "fail"}


def _tap_closable(row: dict) -> bool:
    holder = row.get("holder") or row.get("cell") or ""
    return holder == "commander" and row.get("step") in (None, "build")


# card #1197: a fixed yes/no lost the commander's choice on "extend, flip,
# or kill?" rows. A title is NON-BINARY only when it ends with "?" and its
# final clause (after the last ':' or ' — ') contains " or ". Such a clause
# renders one tap per choice when it parses, and no tap at all
# (display-only, closes nothing) when it does not. Every other title keeps
# yes/no, even with " or " elsewhere in it.
_OR = re.compile(r"\sor\s", re.IGNORECASE)
_CHOICE_SPLIT = re.compile(r"\s*,\s*(?:or\s+)?|\s+or\s+", re.IGNORECASE)
_CHOICE = re.compile(r"^[A-Za-z][A-Za-z0-9'/-]*(?: [A-Za-z0-9'/-]+)?$")
# Three or four words, still a plain token each. A two-word tail is a stem.
_CHOICE_MEDIUM = re.compile(
    r"^[A-Za-z][A-Za-z0-9'/-]*(?: [A-Za-z0-9'/-]+){2,3}$"
)
# "Should we ..." is the question, not the first choice (review #2144).
_STEM = re.compile(
    r"^(?:Should|Do|Does|Is|Are|Can|Will)\s+\S",
    re.IGNORECASE,
)


def _choice_clause(title: str) -> str | None:
    """The final clause of a question title when it offers a choice, else None.

    Only a title ending in '?' qualifies. The clause is the last sentence.
    A ':' or ' — ' inside that sentence still cuts it. A colon in an earlier
    sentence does not (card #1206, row #2076). The clause must contain " or ".
    """
    text = (title or "").strip()
    if not text.endswith("?"):
        return None
    sentence = re.split(r"\.\s+", text[:-1].rstrip())[-1].strip()
    if re.search(r":| \u2014 ", sentence):
        sentence = re.split(r":| \u2014 ", sentence)[-1].strip()
    return sentence if sentence and _OR.search(sentence) else None


def _choices(clause: str) -> list[str] | None:
    """The 2-5 choices of a choice clause ("a, b, or c" / "a or b"), else None.

    The short form is one or two plain words, so a question stem ("Should we
    ship or hold") or a parenthetical ("(now or never)") does not parse.
    card #1206: a comma-separated list of three or more longer phrases is
    the same choice list. A two-part stem stays unparsed, so a binary
    question stays Yes/No. A comma after the final or-part is one phrase,
    not another choice (card #1206, row #2126), so the clause does not parse.
    Three or more options of three or four words, each within 24 characters,
    are a choice list too (card #1206, row #2140). A shorter part in that
    list is a stem, so the clause stays unparsed. A leading interrogative
    (Should, Do, Does, Is, Are, Can, or Will, plus a subject) keeps the
    medium and long forms unparsed (card #1206, review #2144).
    """
    # The part the final " or " introduces must not itself contain a comma.
    if re.search(r"\sor\s[^,]*,", clause, re.IGNORECASE):
        return None
    parts = [p.strip() for p in _CHOICE_SPLIT.split(clause)]
    if not 2 <= len(parts) <= 5:
        return None
    if len({p.lower() for p in parts}) != len(parts):
        return None
    # A comma inside a parenthesis must not become its own tap.
    if any(p.count("(") != p.count(")") for p in parts):
        return None
    if all(len(p) <= 24 and _CHOICE.match(p) for p in parts):
        return parts
    # Row #2140: every option is 3-4 words and still <= 24 characters, so it
    # misses both the short form and the long form. A 1-2 word part is a stem.
    # A leading interrogative is the question itself, not a choice.
    stemmed = bool(parts) and _STEM.match(parts[0])
    if (len(parts) >= 3 and not stemmed
            and all(len(p) <= 24 and _CHOICE_MEDIUM.match(p) for p in parts)):
        return parts
    if (len(parts) >= 3 and not stemmed and any(len(p) > 24 for p in parts)
            and all(p and len(p) <= 120 and "?" not in p for p in parts)):
        return parts
    return None


def _tap_options(row: dict) -> list[dict] | None:
    """Options for a tap-closable row, or None when it must not be a tap."""
    clause = _choice_clause(row.get("title") or "")
    if clause is not None:
        choices = _choices(clause)
        if choices is None:
            return None
        if {c.lower() for c in choices} != {"yes", "no"}:
            return [
                {"label": c[:1].upper() + c[1:], "text": c, "rec": False, "outcome": "pass"}
                for c in choices
            ]
    return [dict(_TAP_YES), dict(_TAP_NO)]


def _questions(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows:
        options = _tap_options(row) if _tap_closable(row) else None
        # A commander row with taps closes only by a tap, so it is never in-session.
        tappable = options is not None
        if options is None:
            options = []
            for opt in row.get("options") or []:
                options.append({
                    "label": opt["label"],
                    "text": opt["text"],
                    "rec": bool(opt.get("rec")),
                    "outcome": None,
                })
            if not options:
                title = row["title"]
                options = [
                    {"label": "Answer on the card", "text": f"Record the commander's decision on card #{row['card_id']}: {title}", "rec": True, "outcome": None},
                    {"label": "Ask for a narrower question", "text": f"Ask the cell to narrow obligation #{row['obligation_id']} before the commander decides.", "rec": False, "outcome": None},
                    {"label": "Park it", "text": f"Park card #{row['card_id']} and say what changed.", "rec": False, "outcome": None},
                ]
        question = {
            "id": f"obl-{row['obligation_id']}",
            "to": row["cell"],
            "to_node": row["cell"],
            "title": row["title"],
            "note": row.get("note") or f"card #{row['card_id']} obligation #{row['obligation_id']}",
            "in_session": _in_session(row) and not tappable,
            "options": options,
        }
        if row.get("source"):
            question["source"] = row["source"]
        if row.get("card_id") is not None:
            question["card"] = row["card_id"]
        if row.get("obligation_id") is not None:
            question["obligation"] = row["obligation_id"]
        out.append(question)
    return out


def drop_answered(rows: list[dict], messages: list[tuple[str, str]], *, commander: str) -> list[dict]:
    """Drop a row only when the commander answered it.

    messages are (from_node, body) pairs. A `Re: <title>` line from any other
    cell leaves the question on the board.
    """
    answered = set()
    for from_node, body in messages:
        if from_node != commander:
            continue
        for match in _ANSWER.finditer(body or ""):
            answered.add(match.group(1).strip())
    return [row for row in rows if row.get("title") not in answered]


def public_board(board: dict) -> dict:
    """The JSON the commander receives. The sort bucket stays off the wire."""
    public = json.loads(json.dumps(board))
    for sess in public.get("sessions") or []:
        sess.pop("bucket", None)
    return public


def envelope(board: dict) -> str:
    """ONE status DM body: a header line, then the board JSON."""
    return "SWARPH-BOARD v1\n" + json.dumps(public_board(board), indent=2, ensure_ascii=False)


def _stable(body: str) -> str:
    text = body.split("\n", 1)[1] if body.startswith("SWARPH-BOARD v1\n") else body
    data = json.loads(text)
    data.pop("updated", None)
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def publish_if_changed(board: dict, previous: str | None, send) -> bool:
    """Call send(envelope) only when the board JSON changed. The clock is not a change."""
    body = envelope(board)
    if previous is not None and _stable(previous) == _stable(body):
        return False
    send(body)
    return True


def build(listing: str, rows: list[dict], *, project: str = "~/swarph") -> dict:
    manager, peers = parse_listing(listing)
    by_cell: dict[str, list[dict]] = {}
    for row in rows:
        by_cell.setdefault(row["cell"], []).append(row)
    sessions = []
    order = {"needs_followup": 0, "in_progress": 1, "stale": 2}
    ranked = []
    for peer in peers:
        waiting = peer["name"] in by_cell
        bucket = _bucket(peer, waiting)
        ranked.append((order[bucket], peer["name"], peer["id"], bucket, peer))
    for _ord, _name, _sid, bucket, peer in sorted(ranked, key=lambda row: row[:3]):
        qs = _questions(by_cell.get(peer["name"], []))
        if bucket == "stale":
            state = "Offline. Reported here so the commander can archive it in the app."
            tone = "done"
        elif bucket == "needs_followup":
            state = "Waiting on the commander."
            tone = "needs"
        elif peer["status"] == "busy":
            state = "Busy, with a next step of its own."
            tone = ""
        elif peer["status"] == "shell":
            state = "In a shell, with a next step of its own."
            tone = ""
        else:
            state = "Idle, with a next step of its own."
            tone = ""
        where = [
            f"{peer['kind']}, {peer['status']}.",
            peer["detail"] or "No further detail on the row.",
        ]
        if bucket == "needs_followup":
            where.append(f"{len(qs)} open row(s) wait on the commander.")
        elif bucket == "stale":
            where.append("This board does not archive it.")
        sessions.append({
            "id": peer["id"],
            "name": peer["name"],
            "state": state,
            "tone": tone,
            "where": where[:4],
            "questions": qs,
            "bucket": bucket,
        })
    groups = [{
        "title": "Your call",
        "items": [
            {"text": f"card #{row['card_id']} obligation #{row['obligation_id']}: {row['title']}"}
            for row in rows
        ],
    }]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {
        "updated": now,
        "projectFolder": project,
        "manager": manager["name"],
        "todoIntro": "Open swarph rows that wait on the commander, one per cell section.",
        "sessions": sessions,
        "groups": groups,
    }


def fill_template(template: str, board: dict) -> str:
    """Replace the JSON inside board-data. The markup on either side stays."""
    start = template.find('<script type="application/json" id="board-data">')
    end = template.find("</script>", start)
    if start < 0 or end < 0:
        raise SystemExit("template has no board-data script")
    open_end = template.find(">", start) + 1
    # A title may hold "</script>": keep every "<" from ending the data block.
    payload = json.dumps(board, indent=2, ensure_ascii=False).replace("<", "\\u003c")
    return template[:open_end] + "\n" + payload + "\n" + template[end:]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--listing", required=True)
    p.add_argument("--rows", required=True)
    p.add_argument("--project", default="~/swarph")
    args = p.parse_args(argv)
    listing = Path(args.listing).read_text(encoding="utf-8")
    rows = json.loads(Path(args.rows).read_text(encoding="utf-8"))
    print(json.dumps(build(listing, rows, project=args.project), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
