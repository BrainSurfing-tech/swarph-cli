"""``swarph board`` — CLI wrappers over the mesh-gateway board endpoints.

The mesh board (projects + cards kanban) was server-only: reachable only via raw
HTTP. This wraps it with the same ergonomics as ``swarph mesh``
(``--as``/``--gateway``/``--token-file``/``--json``). Pure helpers (URL/query +
payload builders, link-merge, formatters) are unit-tested; HTTP is the seam
(reused from mesh.py). Contract from the live gateway OpenAPI — note POST
/board/cards has NO ``stage`` field (the gateway defaults it to ``proposed``;
use ``cards move`` to advance).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

# #532 — negative-branch marker detection. THREE COPIES exist and no single
# suite pins all three: here, mesh-gateway server.py (_accept_state), and
# mesh-gateway scripts/obligation_sweep.py. Unpinned-by-design is not the same
# decision as standalone-by-design — each repo's tests pin the same seven
# phrases. The detector is TWO-SIDED (drop-on-meta-edge, PR #124): it
# over-reads wishes ("must not fail") and under-reads real checks without the
# token ("Otherwise reject"); word boundaries remove the incidental compounds
# (failover, fail-safe, failsafe). Detection is named, never concluded — no
# substring test can know a falsifier exists.
_FAIL_MARKER_RE = re.compile(r"(?<![\w-])fail(?:s|ed|ing|ures?)?(?![\w-])", re.IGNORECASE)

from swarph_cli.capture.paths import card_preimage_path
from swarph_cli.commands._content import ContentError, add_content_args, resolve_content
from swarph_cli.commands._display import sanitize_terminal as _s
from swarph_cli.commands.mesh import (
    _add_common,
    _http_get_json,
    _post_json,
    _resolve_self_name,
    _resolve_self_with_source,
    _resolve_token,
)
from swarph_cli.redact import redact_text, redact_value, encode_outbound_json


_SENTINEL = object()


# ── HTTP: PATCH (mesh.py has GET + POST; the board needs PATCH for move/link) ──

def _patch_json(url: str, body: dict, token: str, *, timeout: float = 10.0) -> tuple[int, dict]:
    data = encode_outbound_json(body, caller="board._patch_json")
    req = urllib.request.Request(
        url, data=data, method="PATCH",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            return exc.code, {"detail": str(exc)}
    except urllib.error.URLError as exc:
        return 0, {"detail": str(exc)}


# ── pure builders (unit-tested) ───────────────────────────────────────────────

def _cards_list_url(gateway: str, *, project=None, stage=None, assignee=None,
                    label=None, search=None) -> str:
    q = {k: v for k, v in (("project", project), ("stage", stage),
                           ("assignee", assignee), ("label", label)) if v}
    if search is not None:  # blank still goes: the gateway refuses it, we do not drop it
        q["q"] = search
    base = f"{gateway.rstrip('/')}/board/cards"
    return f"{base}?{urllib.parse.urlencode(q)}" if q else base


def _normalize_due_at(value: str) -> str:
    """``YYYY-MM-DD`` or ISO datetime → gateway ``due_at`` string (#145)."""
    raw = value.strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return f"{raw}T00:00:00"
    return raw


def _card_add_payload(actor, project_id, title, *, body=None, ai2=False, priority=0,
                      labels=None, due_at=None, opt_out=False) -> dict:
    title = redact_text(title, opt_out=opt_out, caller="board.cards.add")
    p = {"actor": actor, "project_id": int(project_id), "title": title,
         "ai2": bool(ai2), "priority": int(priority)}
    if body:
        p["body"] = redact_text(body, opt_out=opt_out, caller="board.cards.add")
    if labels:
        p["labels"] = list(labels)
    if due_at is not None:
        p["due_at"] = _normalize_due_at(due_at) if due_at else None
    return p


def _obligations_list_url(gateway: str, *, status=None, holder=None,
                          card_id=None, overdue=False) -> str:
    q = {k: v for k, v in (("status", status), ("holder", holder),
                           ("card_id", card_id)) if v is not None}
    if overdue:
        q["overdue"] = "true"
    base = f"{gateway.rstrip('/')}/board/obligations"
    return f"{base}?{urllib.parse.urlencode(q)}" if q else base


def _format_obligations(data: dict) -> str:
    """#590's readout. The empty state must say WHY it might be empty — on the
    endpoint whose purpose is auditable absence, a bare "(none)" cannot be
    distinguished from a filter that named nothing or a grant that hid rows.
    `as_of` always prints: a relative readout without its instant claims more
    than it measured (#145).
    """
    rows = data.get("obligations", [])
    as_of = data.get("as_of", "?")
    if not rows:
        return (f"(no obligations visible — none exist, none match the filter, "
                f"or none in projects you can read; as_of {as_of})")
    lines = []
    for o in rows:
        oid = _s(o.get("id")); card = _s(o.get("card_id"))
        holder = _s(o.get("holder")); status = _s(o.get("status"))
        marks = []
        if o.get("overdue"):
            marks.append("OVERDUE")
        if o.get("unclosable_reason"):
            marks.append(f"UNCLOSABLE:{_s(o['unclosable_reason'])}")
        state = _s(o.get("accept_state"))
        marks.append(f"accept:{state}" if state else "accept:missing")
        if o.get("accept_format") == "json":
            # #1068: a structured row reads evidenced/total — the reviewer
            # checks condition by condition (--json carries each pair).
            conds = o.get("conditions") or []
            ev = sum(1 for x in conds if x.get("evidence"))
            marks.append(f"conds:{ev}/{len(conds)}")
        if o.get("status") != "open":
            # a NULL outcome on a closed row is a pre-#562 legacy close — name
            # the absence rather than print a blank that reads as recorded
            marks.append(f"outcome:{_s(o.get('close_outcome')) or 'none-recorded'}")
        lines.append(f"  #{oid} card={card} holder={holder} status={status} "
                     f"kind={_s(o.get('kind'))}  {' '.join(marks)}")
    lines.append(f"({len(rows)} obligation(s), as_of {as_of})")
    return "\n".join(lines)


def _card_edit_payload(actor, title, body, *, due_at=_SENTINEL, project_id=None,
                       priority=None, opt_out=False) -> dict:
    """#191: the edit patch — title and/or body, the two fields that made a
    card's text write-once until the gateway grew them (BoardCardPatch).

    REFUSES THE EMPTY PATCH. A PATCH carrying only `actor` returns 200 and
    changes nothing — #256's class (accepted, silently unchanged), and for an
    editor it reads as "your correction landed" when nothing did. None means
    "not mentioned"; an empty string is a real value (it clears), so the
    distinction is `is not None`, never truthiness.

    ``due_at=_SENTINEL`` means the caller did not pass ``--due``; an explicit
    empty string clears the due date (#145).

    ``priority`` needs no sentinel: there is no "clear" for it (the column is
    NOT NULL DEFAULT 0), so None unambiguously means "not mentioned". THE RANGE
    IS NOT CHECKED HERE ON PURPOSE — `_validate_priority` on the gateway is the
    single definition, applied at every write path, and #256b is the card about
    what happens when that range lives on one of two paths while a comment
    claims otherwise. A second copy here could drift; the 400 is the answer.
    """
    patch = {"actor": actor}
    if title is not None:
        patch["title"] = redact_text(title, opt_out=opt_out, caller="board.cards.edit")
    if body is not None:
        patch["body"] = redact_text(body, opt_out=opt_out, caller="board.cards.edit")
    if due_at is not _SENTINEL:
        # "" is the gateway's CLEAR sentinel; None means "not mentioned" and the
        # write is skipped while the old date is echoed back (#901).
        patch["due_at"] = _normalize_due_at(due_at) if due_at else ""
    if project_id is not None:
        patch["project_id"] = int(project_id)   # #740: re-home; the gateway gates it (orchestrator + both owners)
    if priority is not None:
        patch["priority"] = int(priority)
    if len(patch) == 1:
        raise ValueError(
            "nothing to edit — pass --title, --body, --due, --project and/or --priority")
    return patch


def _write_card_preimage(actor, gateway, card_id, card, patch, *, opt_out=False) -> Path:
    """Append the card's CURRENT title and body to a local log BEFORE an edit
    replaces them. Returns the path written.

    >>> WHY THE CLIENT AND NOT THE SERVER. <<< #596 is fixed for TITLE only: the
    gateway retains the replaced title in ``body_history`` (mesh-gateway 989c83d,
    live since 2026-09-17 13:22Z) and for a BODY edit appends {by, at, chars} —
    who, when, and the length of the NEW text. The replaced body is gone, and
    #596's side table (the system-wide fix) is a gateway change behind a deploy
    gate. This is the footprint the EDITING MACHINE can keep on its own.

    ponytail: one file, one box. It covers edits issued FROM HERE and nothing
    else — a body replaced from another cell is still unrecoverable, and
    "a transcript is a copy of the board nobody indexes" (drop-on-meta-edge,
    #596) applies to this file too. The side table remains the real fix; this
    only makes the window survivable.
    """
    rec = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "by": actor,
        "gateway": gateway,
        "card": card_id,
        "body_version": card.get("body_version"),
        "prev_title": redact_text(card.get("title"), opt_out=opt_out, caller="board.cards.edit"),
        "prev_body": redact_text(card.get("body"), opt_out=opt_out, caller="board.cards.edit"),
        "new_title": redact_text(patch.get("title"), opt_out=opt_out, caller="board.cards.edit"),
        "new_body": redact_text(patch.get("body"), opt_out=opt_out, caller="board.cards.edit"),
    }
    path = card_preimage_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # A previous line with no trailing newline would MERGE with this one and
    # destroy both records; the reader is json-per-line.
    prefix = ""
    if path.exists() and path.stat().st_size:
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                prefix = "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(prefix + json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def _apply_label(current: list, action: str, label: str) -> list:
    """Compute the NEW label set. Pure, so the read-modify-write is testable
    without a gateway.

    The server takes a FULL REPLACEMENT (labels are a set — a merge-only field
    could never REMOVE one), so `label rm` is unavoidably read-modify-write. That
    is last-writer-wins between two simultaneous editors of the SAME card, which
    the board already has for `stage` and `assignee` — stated rather than hidden,
    because the alternative (server-side add/rm ops) is a bigger surface than
    this card justifies.
    """
    cur = [str(x).strip().lower() for x in (current or [])]
    lab = label.strip().lower()
    if action == "add":
        return cur if lab in cur else cur + [lab]
    return [x for x in cur if x != lab]


def _project_add_payload(actor, slug, title, *, goal=None, opt_out: bool = False) -> dict:
    title = redact_text(title, opt_out=opt_out, caller="board.projects")
    p = {"actor": actor, "slug": slug, "title": title}
    if goal:
        p["goal"] = redact_text(goal, opt_out=opt_out, caller="board.projects")
    return p


def _merge_link(existing: Optional[dict], key: str, value: str) -> dict:
    merged = dict(existing or {})
    merged[key] = value
    return merged


def _link_patch_body(actor: str, key: str, value: str, *, replace: bool = False) -> dict:
    """#727: single-key PATCH. Server refuses same-key clobber unless replace_links."""
    body = {"actor": actor, "links": {key: value}}
    if replace:
        body["replace_links"] = True
    return body


def _project_ref_to_id(value, projects) -> Optional[int]:
    """Resolve a --project ref (numeric id OR slug) to a project_id (pure).

    Digit → passthrough; otherwise slug-lookup in the projects list. None if the
    slug is unknown so the caller can error clearly instead of sending a bad query.
    """
    if value is None:
        return None
    s = str(value)
    if s.isdigit():
        return int(s)
    for p in projects or []:
        if p.get("slug") == s:
            return p.get("id")
    return None


# ── formatters (unit-tested) ──────────────────────────────────────────────────

def _cards_of(data):
    return data.get("cards", []) if isinstance(data, dict) else (data or [])


def _rel_due(days_until) -> str:
    """Spell the relative age — a bare date makes the reader compute (#145)."""
    if days_until is None:
        return "?"
    n = int(days_until)
    if n < 0:
        d = -n
        return "1 day ago" if d == 1 else f"{d} days ago"
    if n == 0:
        return "today"
    return "in 1 day" if n == 1 else f"in {n} days"


def _format_due_head(data) -> list[str]:
    """Render the list endpoint's `due` summary + dated cards at the head.

    Built ONLY from the LIST response (#661: GET /board/cards/{id} returns
    due_state=None even when due_at is set — a single-card readout would
    report zero overdue forever with no error).
    """
    if not isinstance(data, dict):
        return []
    due = data.get("due")
    if not isinstance(due, dict):
        return []
    lines = [
        f"due:  overdue={due.get('overdue', 0)}  today={due.get('today', 0)}  "
        f"upcoming={due.get('upcoming', 0)}  undated={due.get('undated', 0)}"
    ]
    # Prefer overdue, then today, then upcoming — sorted by days_until ascending
    # so the most overdue sits first. Pull rows from the cards array (the due
    # block itself is counts only).
    dated = [c for c in _cards_of(data)
             if c.get("due_state") in ("overdue", "today", "upcoming")]
    order = {"overdue": 0, "today": 1, "upcoming": 2}
    dated.sort(key=lambda c: (
        order.get(c.get("due_state"), 9),
        c.get("days_until") is None,
        c.get("days_until") if c.get("days_until") is not None else 0,
    ))
    for c in dated:
        title = _s(c.get("title") or "")
        if len(title) > 60:
            title = title[:57] + "..."
        lines.append(
            f"  #{c.get('id')}  {c.get('due_state'):<9}  "
            f"{_rel_due(c.get('days_until')):<14}  {title}"
        )
    if not dated and (due.get("overdue") or due.get("today") or due.get("upcoming")):
        # Counts say something is dated but this page's cards don't carry them
        # (filtered list / pagination). Say so — silent empty is the #145 lie.
        lines.append("  (dated cards not in this page — widen the list filter)")
    elif not dated:
        lines.append("  (none dated in this list)")
    return lines


def _format_cards(data) -> str:
    head = _format_due_head(data)
    rows = _cards_of(data)
    if isinstance(data, dict) and "searched" in data:
        # #931: a zero must say how many cards it looked at.
        head = [f"searched {data['searched']} cards: {len(rows)} match"] + (
            [""] + head if head else [])
    if not rows:
        body = ["(no cards)"]
    else:
        body = [f"{'ID':>4}  {'STAGE':<9} {'PRJ':>4} {'AI²':<3} TITLE"]
        for c in rows:
            ai2 = "AI²" if c.get("ai2") else ""
            body.append(f"{c.get('id',''):>4}  {c.get('stage',''):<9} "
                        f"{c.get('project_id',''):>4} {ai2:<3} {_s(c.get('title'))}")
    if head:
        return "\n".join(head + [""] + body)
    return "\n".join(body)


def _format_card(card: dict) -> str:
    lines = [
        f"#{card.get('id')}  [{card.get('stage')}]  project={card.get('project_id')}"
        f"  assignee={_s(card.get('assignee')) or '-'}  {'AI²' if card.get('ai2') else ''}",
        f"  {_s(card.get('title'))}",
    ]
    if card.get("body"):
        lines.append(f"\n{_s(card['body'])}")
    links = card.get("links") or {}
    if links:
        lines.append("\nlinks:")
        for k, v in links.items():
            lines.append(f"  {_s(k)}: {_s(v)}")
    return "\n".join(lines)


def _format_stage_history(card: dict) -> str:
    """GET /board/cards/{id} already carries ``stage_history``; #802 is the
    default render. Each entry is ``stage / by / at``; a ``gate`` object is
    printed only when the gateway stamped one — absent is not ``gate=-``.
    Dumping the JSON blob would pass a naive check and hide the stamp."""
    cid = card.get("id")
    if "stage_history" not in card:
        return (f"card #{cid} stage={_s(card.get('stage')) or '-'} "
                f"stage_history ABSENT (gateway predates the column, or this "
                f"payload is not a card)")
    hist = card.get("stage_history")
    if not isinstance(hist, list):
        return (f"card #{cid} stage={_s(card.get('stage')) or '-'} "
                f"stage_history unreadable (not a list)")
    lines = [f"card #{cid} stage={_s(card.get('stage')) or '-'} "
             f"{len(hist)} transition(s)"]
    if not hist:
        lines.append("  (empty)")
        return "\n".join(lines)
    for e in hist:
        if not isinstance(e, dict):
            lines.append(f"  {_s(e)}")
            continue
        line = (f"  {_s(e.get('stage')) or '-'}  by={_s(e.get('by')) or '-'}  "
                f"at={_s(e.get('at')) or '-'}")
        gate = e.get("gate")
        if isinstance(gate, dict):
            missing = ", ".join(_s(m) for m in (gate.get("missing") or [])) or "none"
            not_passed = ", ".join(_s(m) for m in (gate.get("not_passed") or [])) or "none"
            labels = ", ".join(_s(lb) for lb in (gate.get("labels") or [])) or "-"
            gf = gate.get("grandfathered")
            line += (f"  gate={_s(gate.get('mode')) or '-'} "
                     f"flip_at={_s(gate.get('flip_at')) or '-'} "
                     f"menu_v={gate.get('menu_version') if gate.get('menu_version') is not None else '-'} "
                     f"labels={labels} missing={missing} not_passed={not_passed}")
            if gf is not None:
                line += f" grandfathered={gf}"
        lines.append(line)
    return "\n".join(lines)


def _format_schedules(data) -> str:
    """Card #1522: one readable line per job (host, unit, schedule, next run)."""
    def field(value):
        text = str(value or "").replace("\n", " ").replace("\r", " ").replace("\t", " ")
        return _s(text.replace("\u2028", " ").replace("\u2029", " "))

    hosts = data.get("hosts", {}) if isinstance(data, dict) else {}
    if not hosts:
        return "(no snapshot from any host since gateway restart)"
    lines = []
    for host in sorted(hosts):
        snap = hosts[host] or {}
        jobs = snap.get("jobs", []) or []
        if not jobs:
            lines.append(f"{field(host)}  (no jobs)")
            continue
        for job in jobs:
            next_run = job.get("next_run")
            lines.append(
                f"{field(job.get('host') or host)}  "
                f"{field(job.get('unit_or_cron_line'))}  "
                f"{field(job.get('schedule'))}  next={field(next_run if next_run is not None else '-')}")
    return "\n".join(lines) if lines else "(no jobs)"


def _format_projects(data) -> str:
    rows = data.get("projects", []) if isinstance(data, dict) else (data or [])
    if not rows:
        return "(no projects)"
    lines = [f"{'ID':>4}  {'SLUG':<22} TITLE"]
    for p in rows:
        lines.append(f"{p.get('id',''):>4}  {_s(p.get('slug')):<22} {_s(p.get('title'))}")
    return "\n".join(lines)


# ── #181: the card IS a thread ────────────────────────────────────────────────
# The gateway has carried `GET /board/cards/{id}/thread` and the card-gated attach
# path since 2026-08-05, and NOTHING COULD REACH THEM. No CLI verb existed, so the
# card↔DM fusion lived entirely in the database and the OpenAPI schema: shipped,
# deployed, and invisible to every human and cell. Found the way these are always
# found — I tried to write a finding onto a card and had to send a DM instead.

def _thread_url(gateway: str, card_id: int, *, limit: Optional[int] = None) -> str:
    base = f"{gateway.rstrip('/')}/board/cards/{card_id}/thread"
    return f"{base}?limit={limit}" if limit else base


def _project_owner_orchestrator(gw: str, token: str, project_id) -> Optional[str]:
    """Resolve ``projects.owner_orchestrator`` for a card's project_id.

    >>> THE CARD PAYLOAD DOES NOT CARRY THE OWNER (#864). <<< Measured
    2026-09-17: GET /board/cards/{id} has assignee/project_id and no owner
    field; GET /board/projects rows carry ``owner_orchestrator`` (NOT NULL on
    the server). A second call is required — inventing a sentinel peer is the
    #259 failure mode this helper exists to avoid.
    """
    if project_id is None:
        return None
    st, data = _http_get_json(f"{gw.rstrip('/')}/board/projects", token)
    if st != 200:
        return None
    return _owner_from_projects(data, project_id)


def _owner_from_projects(data, project_id):
    rows = data if isinstance(data, list) else (data or {}).get("projects", [])
    for row in rows or []:
        if row.get("id") == project_id or str(row.get("id")) == str(project_id):
            owner = (row.get("owner_orchestrator") or "").strip()
            return owner or None
    return None


def _thread_recipient(
    card: dict,
    explicit_to: Optional[str],
    *,
    owner_orchestrator: Optional[str] = None,
) -> "tuple[str, str]":
    """Who a card-thread post is addressed to, and why.

    Order: ``--to`` > card assignee > project ``owner_orchestrator`` (#864).
    Returns ``(to_node, reason)`` so the confirmation line can name the choice.

    >>> RAISES RATHER THAN INVENTING A SENTINEL. <<< POST /messages requires
    exactly one of {to_node, channel}, so a card post needs a real recipient. The
    tempting move is a placeholder like "board" or "__card__" — but board card
    #259 measured what the gateway does with an unregistered to_node: it returns
    200 and the message is addressed to nobody, indistinguishable from delivery.
    A placeholder here would manufacture that defect once per card post.
    """
    if explicit_to:
        return explicit_to, "--to"
    assignee = card.get("assignee")
    if assignee:
        return assignee, "card assignee"
    if owner_orchestrator:
        return owner_orchestrator, "project owner_orchestrator"
    raise RuntimeError(
        f"card #{card.get('id')} has no assignee and project owner_orchestrator "
        f"is unresolvable, so there is no default recipient for a thread post — "
        f"pass --to <peer>. (A card post is still a DM on the wire; it needs "
        f"someone to be addressed to.)"
    )


def _peer_grants_url(gw: str, peer: str) -> str:
    return (f"{gw.rstrip('/')}/peers/"
            f"{urllib.parse.quote(peer, safe='')}/grants")


# Level rank shared with the gateway's RBAC union (server._GRANT_LEVEL_RANK):
# only used to pick the best matching grant for the why-line, never for
# the entitlement decision itself.
_DEV_EXTRACT_GRANT_RANK = {"member": 1, "read": 1, "propose": 2, "write": 2,
                           "execute": 3, "admin": 4}


def _dev_extract_entitlement(gw: str, token: str, self_name: str,
                             project_slug: str) -> tuple:
    """Runner entitlement for dev-extract private rows (card #1410 rework).

    Exactly ONE ``GET /peers/{peer}/grants`` per run. Entitled only when a
    row with ``grant_type == "board"``, ``target == project_slug``,
    ``level == "execute"`` AND ``direct is True`` is present — the runner's
    OWN direct execute grant (exact grantee match). A ``'*'`` grantee row or
    a group-inherited execute grant never counts, even though the live
    gateway's ``POST /authz/check`` effective verdict reports both with
    ``via_group None`` (``'*'`` row) or ``via_group ALL`` over direct
    (best-level tie) — reading that verdict was the F1/F2 defect.
    Returns ``(entitled, best_level, best_via, state)`` with ``state`` one of
    ``"ok"`` / ``"unavailable"`` (bad status/body) / ``"unreachable"``
    (transport failure); anything but ``"ok"`` fails closed, never open.
    """
    try:
        st, data = _http_get_json(_peer_grants_url(gw, self_name), token)
    except Exception:
        return False, None, None, "unreachable"
    if st == 0:
        return False, None, None, "unreachable"
    if not (st and 200 <= st < 300) or not isinstance(data, dict):
        return False, None, None, "unavailable"
    grants = data.get("grants")
    if not isinstance(grants, list):
        return False, None, None, "unavailable"
    rows = [g for g in grants
            if isinstance(g, dict)
            and g.get("grant_type") == "board"
            and g.get("target") == project_slug]
    entitled = any(g.get("level") == "execute" and g.get("direct") is True
                   for g in rows)
    best = None
    for g in rows:
        if (best is None or _DEV_EXTRACT_GRANT_RANK.get(g.get("level"), 0)
                > _DEV_EXTRACT_GRANT_RANK.get(best.get("level"), 0)):
            best = g
    if best is None:
        return entitled, None, None, "ok"
    via = best.get("via_group")
    if not (isinstance(via, str) and via):
        via = "direct" if best.get("direct") is True else "wide"
    return entitled, best.get("level"), via, "ok"


def _dev_extract_privacy_line(card, project_slug, entitled: bool,
                              level, via, state: str,
                              runner: str = "?", source: str = "?",
                              gw_unreachable: bool = False) -> str:
    """The one plain private-rows line for a dev-extract run (card #1410).

    Names the runner (name + where the identity came from) and the actual
    reason: shown on the runner's own direct execute grant, else the
    missing direct grant with the best matching board grant beside it (a
    best ``level=execute`` there is group/wide, never the runner's own —
    the line never claims otherwise), an unreachable or unavailable grant
    check, an unresolvable project, or no card at all. Carries no repo
    names, so it is safe on every path (print, post, --json stderr).
    """
    who = f"runner {runner} via {source}"
    if card is None:
        if gw_unreachable:
            return ("private rows: withheld "
                    "(gateway unreachable, so no project grant to check)")
        return "private rows: withheld (no card, so no project grant to check)"
    if not project_slug:
        return ("private rows: withheld (project unresolvable, "
                "so no project grant to check)")
    if entitled:
        return (f"private rows: shown for project {project_slug} "
                f"({who}: direct execute grant; repos from card-allowlist)")
    if state == "unreachable":
        return (f"private rows: withheld for project {project_slug} "
                f"({who}: gateway unreachable, so no grant to check)")
    if state != "ok":
        return (f"private rows: withheld for project {project_slug} "
                f"({who}: grant check unavailable)")
    if level is None:
        return (f"private rows: withheld for project {project_slug} "
                f"({who}: no direct execute grant; no board grant at all)")
    lvl = level if isinstance(level, str) and level else "none"
    return (f"private rows: withheld for project {project_slug} "
            f"({who}: no direct execute grant; "
            f"best board grant: level={lvl}, via={via})")


def _say_line(resp: dict, card_id, to_node: str, *, reason: Optional[str] = None) -> str:
    """The post confirmation — AND any obligation the post just DISCHARGED.

    >>> THE GATEWAY ALREADY SAID SO AND THIS CLI THREW IT AWAY. <<< POST
    /messages returns `closed_obligations: [ids]` (server.py:4077-4099): any
    message a HOLDER posts to a thread closes their oldest open obligation on
    it, unconditionally, without consulting the `accept` falsifier #532 added.
    The old formatter read `id` only, so the terminal printed "posted id=NNN"
    and nothing else.

    MEASURED CONSEQUENCE (science-claude, card #562): obligation #22 on card
    #544 closed at 06:59:15 on a status post whose literal content was that the
    work was NOT done — one membrane passing, four CANNOT_EVALUATE, two
    proposals unstarted. IT STAYED WRONGLY CLOSED FOR SIX HOURS while its holder
    said in five further messages that it was unmet, and nothing compared the
    two. `obligation_sweep.py` could not catch it either: that sweep selects
    `status = 'open'`, so a wrongly-closed row falls out of the set forever.

    The signal existed, was correct, and travelled the wire. It died at the last
    hop, in the formatter. A one-line print is not the fix for the auto-close
    POLICY (that is #562's own question) -- it is the fix for the holder not
    being told, which is what made six hours of divergence possible.
    """
    if reason:
        line = (f"posted id={resp.get('id')} onto card #{card_id} "
                f"(to {to_node}; {reason})")
    else:
        line = f"posted id={resp.get('id')} onto card #{card_id} (to {to_node})"
    closed = resp.get("closed_obligations") or []
    if closed:
        ids = ", ".join(f"#{i}" for i in closed)
        line += (f"\n  >>> THIS POST CLOSED OBLIGATION {ids}. <<< Posting to a "
                 f"thread discharges your oldest open obligation on it — the "
                 f"accept check was NOT evaluated. If the work is not actually "
                 f"done, say so now: a closed obligation leaves the sweep set "
                 f"and nothing will chase it again.")
    return line


def _card_say_payload(from_node: str, to_node: str, kind: str, content: str,
                      thread_uuid: str, *, opt_out=False) -> dict:
    content = redact_text(content, opt_out=opt_out, caller="board.cards.say")
    return {
        "from_node": from_node,
        "to_node": to_node,
        "kind": kind,
        "content": content,
        "thread_id": thread_uuid,
    }


class _GuardedPostUnavailable(Exception):
    """The gateway does not support safe retries of card posts."""


def _run_cards_say(gw: str, token: str, self_name: str, card_id: int,
                   content: str, kind: str, to_node: Optional[str], aj: bool, *,
                   opt_out: bool = False, verb: str = "say",
                   pre_post_check: Callable[[], str | None] | None = None,
                   card_snapshot=None, idempotency_key=None) -> int:
    """Post `content` onto a card's thread (shared by `say` + `dev-extract`).

    Factored out of the `say` block without behavior change: fetch the card,
    refuse a threadless card by name, default the recipient
    (--to > assignee > project owner_orchestrator), POST /messages, render the
    confirmation (including any discharged obligation, #562). `dev-extract`
    posts through this so both verbs keep ONE recipient/redaction path.
    Its pre-post check runs only after the recipient is resolved.
    """
    st, card = ((200, card_snapshot) if card_snapshot is not None else
                _http_get_json(f"{gw}/board/cards/{card_id}", token))
    if st != 200:
        print(f"swarph board cards {verb}: cannot read card #{card_id}: "
              f"{card.get('detail', card)}", file=sys.stderr)
        return 1
    thread_uuid = card.get("thread_uuid")
    if not thread_uuid:
        # Named refusal, not a silent no-op. Same reason the gateway 409s.
        print(f"swarph board cards {verb}: card #{card_id} has no bound thread "
              f"(it predates #181a). Run scripts/migrate_card_threads.py on "
              f"the gateway host.", file=sys.stderr)
        return 1
    # #864: card GET has no owner field — only fetch projects when the
    # cheaper defaults (explicit --to, card assignee) are absent.
    owner = None
    if not to_node and not card.get("assignee"):
        owner = _project_owner_orchestrator(gw, token, card.get("project_id"))
    try:
        to_node, reason = _thread_recipient(
            card, to_node, owner_orchestrator=owner,
        )
    except RuntimeError as exc:
        print(f"swarph board cards {verb}: {exc}", file=sys.stderr)
        return 1
    payload = _card_say_payload(self_name, to_node, kind, content, thread_uuid,
                                opt_out=opt_out)
    if pre_post_check is not None:
        refusal = pre_post_check()
        if refusal is not None:
            print(f"swarph board cards {verb}: {refusal}; nothing posted",
                  file=sys.stderr)
            return 1
    url = f"{gw}/messages"
    if idempotency_key is not None:
        # A distinct route feature-detects safely: old gateways may ignore
        # unknown JSON fields on /messages and would post without a guard.
        url = f"{gw}/board/cards/{card_id}/posts"
        payload.update(idempotency_key=idempotency_key,
                       expected_project_id=card["project_id"])
    st, d = _post_json(url, payload, token)
    if idempotency_key is not None and st in (404, 405):
        raise _GuardedPostUnavailable
    # A 403 here carries the gateway's explanation that attaching PUBLISHES
    # to everyone who can read the card, now and in future, so it needs an
    # explicit `propose` grant. `_out` passes `detail` through whole; it does
    # not need help, and a second copy of that logic is a second thing to
    # keep in sync.
    return _out(
        st, d, lambda x: _say_line(x, card_id, to_node, reason=reason), aj,
    )


_NO_TIMEOUT = "NO TIMEOUT — this never goes red on its own; pass --timeout-hours if it should"


def _parse_accept_conditions(accept):
    """#1068: read a stored accept the way the gateway does — a JSON row
    yields {"pass", "fail"}, prose or missing yields None. Never raises:
    a render helper must not 500 a listing over one odd row."""
    if not accept or not str(accept).strip():
        return None
    try:
        obj = json.loads(str(accept))
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("pass"), list):
        return None
    passes = [p for p in obj["pass"]
              if isinstance(p, dict) and isinstance(p.get("id"), str)
              and isinstance(p.get("text"), str)]
    if len(passes) != len(obj["pass"]) or not passes:
        return None
    fails = obj.get("fail", [])
    return {"pass": [{"id": p["id"], "text": p["text"]} for p in passes],
            "fail": [f for f in fails if isinstance(f, str)]}


def _accept_line(accept) -> str:
    """#532's mint-time falsifier readout — shared by the pre-#591 and the §2
    success lines, because the rule is about the MOMENT, not the response
    shape: a row with no accept check reads RED in the sweep and looks
    identical to a sound one the instant after it is minted."""
    if not accept:
        return ("NO ACCEPT CHECK — reads RED in the sweep; pass --accept "
                "\"PASS = ... | FAIL = ...\" naming an observable and a way "
                "it comes out negative")
    parsed = _parse_accept_conditions(accept)
    if parsed is not None:
        # #1068: a structured check reads condition by condition, not as a blob.
        line = "; ".join(f"{p['id']}: {p['text']}" for p in parsed["pass"])
        if parsed["fail"]:
            line += " | FAIL: " + "; ".join(parsed["fail"])
        return f"accept: {line}"
    if not _FAIL_MARKER_RE.search(str(accept)):
        return ("accept check has NO FAIL BRANCH — marked NO-FAIL-BRANCH in "
                "the sweep; a check that cannot come out negative is not one")
    return f"accept: {_s(accept)}"


def _thread_line(d) -> str:
    return (f"thread {d.get('thread_uuid')} — work lands IN that thread; CLOSE "
            f"it with `swarph board obligations close {d.get('id')}` plus an "
            f"outcome and evidence; a plain `mesh send` cannot close it "
            f"(#509/#562 — the VERB is the mechanism, the thread is where it lands)")


def _hours_token(n) -> str:
    if isinstance(n, float) and n.is_integer():
        n = int(n)
    return str(n)


def _clock_line(d) -> str | None:
    """The due-date clock (#935). It starts when the row is taken, not now.

    `clock_hours` is the menu step's hours, or the `--hours` override.
    `timeout_at` is a different clock — when the row reads OVERDUE — and
    is not this line. Absent fields mean an older gateway; the caller
    keeps its previous sentence rather than inventing a clock.
    """
    hours = d.get("clock_hours")
    if hours is None:
        return None
    source = d.get("clock_source") or "menu"
    menu = d.get("menu_hours")
    if (source == "override" and isinstance(menu, (int, float))
            and not isinstance(menu, bool) and menu
            and isinstance(hours, (int, float)) and not isinstance(hours, bool)):
        if hours % menu == 0:
            detail = f"override, {int(hours // menu)}x menu {_hours_token(menu)}h"
        else:
            detail = f"override, menu {_hours_token(menu)}h"
    else:
        detail = str(source)
    return f"clock: {_hours_token(hours)}h ({detail}) — STARTS ON TAKE, not now"


def _format_ask(d) -> str:
    """Name the obligation, who owes it, and the deadline clock.

    >>> NAMING THE DEADLINE OR ITS ABSENCE IS THE POINT, NOT DECORATION. <<< #145's
    lesson, one layer over: "0 overdue" must not be able to mean "nobody set dates".
    The deadline is the due-date clock (`clock_hours`): the menu step's hours,
    or the `--hours` override, and it STARTS ON TAKE, not at mint (#935).
    `timeout_at` is the other clock — when the row READS OVERDUE — and is
    printed under that name, never as the deadline. A response that carries
    neither clock says NO TIMEOUT, because an obligation with no timeout never
    goes red on its own and the operator has to be told that AT THE MOMENT
    THEY CREATE IT.

    #532 applies the same rule to the falsifier: an obligation with no accept
    check reads RED in the sweep, and one whose check has no FAIL branch is
    marked NO-FAIL-BRANCH — both are said AT MINT TIME, because afterwards the
    rows look identical to sound ones.
    """
    when = d.get("timeout_at")
    clock = _clock_line(d)
    # #1795: gateway dedup returns an existing open row with already_open=true.
    prefix = (f"already open: #{d.get('id')}"
              if d.get("already_open") else f"obligation #{d.get('id')}")
    head = (f"{prefix} on card #{d.get('card_id')}: "
            f"{d.get('holder')} owes it, status={d.get('status')}")
    if clock:
        extra = f"\n  {clock}"
        extra += f"\n  overdue after {when}" if when else f"\n  {_NO_TIMEOUT}"
    else:
        deadline = f"overdue after {when}" if when else _NO_TIMEOUT
        head = f"{head}, {deadline}"
        extra = ""
    return (f"{head}{extra}\n"
            f"  {_accept_line(d.get('accept'))}\n"
            f"  {_thread_line(d)}")


def _format_thread(data) -> str:
    msgs = data.get("messages", []) if isinstance(data, dict) else (data or [])
    card_id = data.get("card_id") if isinstance(data, dict) else None
    if not msgs:
        # NOT "(no messages)" alone — an empty thread and an unreadable one must not
        # render the same. The gateway 403s an unreadable card and 409s an unmigrated
        # one, so reaching here with [] genuinely means nobody has posted yet.
        return f"card #{card_id}: thread is empty — no messages posted yet"
    lines = [f"card #{card_id} — {len(msgs)} message(s)"]
    for m in msgs:
        ts = (m.get("created_at") or "")[:16].replace("T", " ")
        lines.append(
            f"\n  [{m.get('id')}] {ts}  {_s(m.get('from_node'))} -> "
            f"{_s(m.get('to_node'))}  ({_s(m.get('kind'))})"
        )
        for ln in (_s(m.get("content")) or "").splitlines():
            lines.append(f"      {ln}")
    return "\n".join(lines)


# ── #591: the card step graph (contract v0.4.1) ───────────────────────────────
# ask/graph/take/decline/amend. Every success prints its next act and every
# refusal is the gateway's `detail` verbatim (`_out`) — the contract's premise
# is that a refusal naming its fix is a step, and one that only says no is the
# gap cells route around. Nothing here derives state: the gateway's `state`,
# `take_with`, `close_with`, `warn` strings are printed, never reconstructed.

def _step_list(values) -> list[str]:
    """`--needs a,b --needs +c` → ['a', 'b', 'c']. Repeated flags and comma
    lists both flatten (a plain `store` kept only the LAST `--needs`, silently
    — #591 review), and the contract's `+step` spelling (§1) drops its sign:
    sent verbatim, `+build` is off-menu and 400s. A `-step` keeps its sign for
    `_amend_payload` to route."""
    if isinstance(values, str):
        values = [values]
    names = (s.strip().lstrip("+") for v in values or [] for s in str(v).split(","))
    return [n for n in names if n]


def _json_flag(flag: str, value: str):
    """Parse a --*-json flag locally (#1068): invalid JSON is refused here
    (exit 2 via the caller's ValueError catch), never sent as a string the
    gateway would have to guess at."""
    try:
        return json.loads(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{flag} is not valid JSON: {exc}")


def _ask_payload(self_name, what, *, holder=None, step=None, needs=None, hours=None,
                 done=None, accept=None, accept_json=None, kind="action",
                 timeout_hours=None, task=None, task_needs=None, opt_out=False) -> dict:
    """POST /board/cards/{id}/ask body. None = not mentioned = key ABSENT (#191's
    rule; test_532 pins that a null `accept` on the wire would overwrite the
    gateway's own normalization). No holder → `requested`; `me` → the caller's
    own `--as` identity (the contract binds `me` to the token, never to an env
    var). `needs` is whatever `--needs` collected — see `_step_list`.
    """
    if accept is not None and accept_json is not None:
        raise ValueError("pass --accept or --accept-json, not both — "
                         "one check per row")
    what = redact_text(what, opt_out=opt_out, caller="board.cards.ask")
    p = {"what": what, "created_by": self_name, "kind": kind}
    if holder is not None:
        p["holder"] = self_name if holder == "me" else holder
    if step is not None:
        p["step"] = step
    if needs is not None and _step_list(needs):
        p["needs"] = _step_list(needs)  # an empty --needs is "no extra edges" = the key absent
    if hours is not None:
        p["hours"] = hours
    if done is not None:
        p["done"] = redact_text(done, opt_out=opt_out, caller="board.cards.ask")
    if accept is not None:
        p["accept"] = redact_text(accept, opt_out=opt_out, caller="board.cards.ask")
    if accept_json is not None:
        p["accept_json"] = redact_value(accept_json, opt_out=opt_out, caller="board.cards.ask")
    if timeout_hours is not None:
        p["timeout_hours"] = timeout_hours
    if task is not None:
        p["task"] = task
    if task_needs is not None and _step_list(task_needs):
        p["task_needs"] = _step_list(task_needs)
    return p


def _ask_line(d) -> str:
    """§2's stdout-on-success, keyed on the gateway's `state`. A response with
    no `state` is the pre-#591 shape — `_format_ask` keeps rendering it
    (test_307/test_532 pin that output). The gateway sets `state` on EVERY
    ask since #591, so the #532/#145 mint-time lines (NO ACCEPT CHECK /
    NO-FAIL-BRANCH; and on an unstepped row NO TIMEOUT + the thread/close
    hint) are appended here too — a live row not yet closed looks identical
    to a sound one the instant after this prints. `warn` prints last, on its
    own line, verbatim: the step-less ask is legal and buys no gate credit,
    and the moment it is minted is the only moment that is not silent.

    Contract §2 also carries `menu fleet vN`, `still missing on #20: …`,
    `ack by +24h`, `due +24h after build closes`, `(evidence: pull/57) ·
    unblocked: …` — fields the live response (b6a7bb1) does not send
    (`menu_source`, `missing`, `ack_by`, `due`, `evidence`, `unblocked`), and
    the rule above forbids deriving them here or reading the graph a second
    time. Each prints in its contract position the moment the gateway sends
    it; absent, the line is byte-identical to today's (#591 review item 2 —
    the gateway half is the open hypothesis)."""
    state = d.get("state")
    if state is None:
        return _format_ask(d)
    n = d.get("id"); card = d.get("card_id")
    step = _s(d.get("step")) or "unstepped"
    if d.get("task"):
        step = f"{step} {_s(d.get('task'))}"
    holder = _s(d.get("holder")); take = _s(d.get("take_with"))
    missing = ", ".join(_s(m) for m in d.get("still_missing") or [])  # the gateway's field (mesh-gateway #157)
    already_open = bool(d.get("already_open"))
    lead = f"already open: #{n}" if already_open else f"minted #{n}"
    if state == "requested":
        elig = ", ".join(_s(e) for e in d.get("eligible") or []) or "(nobody)"
        menu = (f"menu {_s(d['menu_source'])} " if d.get("menu_source") else "menu ") + \
            f"v{d.get('menu_version') or '-'}"
        line = (f"{lead} requested ({step} on #{card}) · offered to: {elig} · {menu}"
                + (f" · still missing on #{card}: {missing}" if missing else "")
                + f" — take with: {take}")
    elif state == "offered":
        ack = f", ack by {_s(d['ack_by'])}" if d.get("ack_by") else ""
        line = (f"{lead} offered to {holder} ({step} on #{card}{ack}) — "
                f"{holder} takes with: {take}")
    elif state == "open":
        due = f", due {_s(d['due'])}" if d.get("due") else ""
        open_head = f"already open: #{n}" if already_open else f"#{n} open"
        line = (f"{open_head} ({holder}, {step} on #{card}{due}) — close with: swarph board "
                f"obligations close {n} --outcome pass --evidence \"<container>\"")
    else:
        line = f"{lead} {step} on #{card} · {_s(state)}"
        if d.get("evidence"):
            line += f" (evidence: {_s(d['evidence'])})"
        if d.get("unblocked"):
            line += " · unblocked: " + ", ".join(_s(u) for u in d["unblocked"])
        if missing:
            line += f" · still missing: {missing}"
    if not str(state).startswith("closed"):
        clock = _clock_line(d)
        if clock:
            # #935: the due-date clock, then the overdue clock under its own name.
            # A stepped mint used to say neither, so --timeout-hours was read as the due date.
            line += "\n  " + clock
            if d.get("timeout_at"):
                line += "\n  overdue after " + _s(d["timeout_at"])
        line += "\n  " + _accept_line(d.get("accept"))
        if d.get("step") is None:
            # unstepped: no menu clock, no container — the pre-#591 rules hold
            if not d.get("timeout_at"):
                line += "\n  " + _NO_TIMEOUT
            line += "\n  " + _thread_line(d)
    if d.get("warn"):
        line += "\n" + _s(d["warn"])
    return line


def _confirm_flow_payload(actor: str, holders, what=None, *, opt_out=False) -> dict:
    """#801: {actor, holders: {step: peer}, what}. `--holder STEP=PEER` is parsed here so a
    malformed override is refused before the request, naming the form."""
    body = {"actor": actor}
    if holders:
        out = {}
        for h in holders:
            step, _, peer = h.partition("=")
            step, peer = step.strip(), peer.strip()      # strip FIRST: "build= " is not a holder
            if not step or not peer:
                raise ValueError(f"--holder wants STEP=PEER, got {h!r}")
            out[step] = peer
        body["holders"] = out
    if what:
        body["what"] = redact_text(what, opt_out=opt_out, caller="board.cards.confirm-flow")
    return body


def _confirm_flow_line(d) -> str:
    """One line per minted row, then the flow state. A confirm that minted nothing
    says so rather than printing an empty list."""
    minted = d.get("minted") or []
    flow = d.get("flow") or {}
    lines = [f"card #{d.get('card_id')}: flow {'CONFIRMED' if flow.get('confirmed') else 'still unconfirmed'} "
             f"by {_s(d.get('by'))} — {len(minted)} row(s) minted"]
    for m in minted:
        lines.append(f"  {_s(m.get('step'))} -> #{m.get('id')} holder={_s(m.get('holder'))} "
                     f"state={_s(m.get('state'))}")
    if not minted:
        lines.append("  nothing to mint: every mandatory step already has a row")
    return "\n".join(lines)


def _format_graph(g) -> str:
    """GET /board/cards/{id}/graph: one header, one line per menu step (every
    step at every stage — the read renders the menu, not only the rows), then
    the `unstepped` section. `eligible` prints only when the gateway sent it
    (non-null): it is computed for missing/unstaffable steps only, and printing
    `eligible=-` on a closed step would read as "nobody may hold this"."""
    menu = g.get("menu") or {}
    gate = g.get("gate") or {}
    missing = ", ".join(_s(m) for m in g.get("missing") or []) or "none"
    flow = g.get("flow") or {}
    # #801: the flow is DERIVED and provisional until confirmed at spec/plan/build.
    # Say so in the header, with the act that confirms it — the gateway refuses
    # those moves until then, and a refusal whose remedy is not printed is a stall.
    flow_txt = ("" if not flow else
                (" · flow: confirmed" if flow.get("confirmed") else
                 f" · flow: UNCONFIRMED ({len(flow.get('unconfirmed') or [])} step(s) — "
                 f"swarph board cards confirm-flow {g.get('card_id')})"))
    lines = [f"card #{g.get('card_id')} stage={_s(g.get('stage')) or '-'} "
             f"implied={_s(g.get('stage_implied')) or '-'} "
             f"gate={_s(gate.get('mode')) or '-'} flip_at={_s(gate.get('flip_at')) or '-'} "
             f"menu {_s(menu.get('source')) or '?'} v{menu.get('version') or '-'} · missing: {missing}"
             + flow_txt]
    for s in g.get("steps") or []:
        needs = ", ".join(
            (f"{_s(n.get('step'))} — no row" if n.get("row_id") is None else
             f"{_s(n.get('step'))} #{n.get('row_id')} "
             f"{'ok' if n.get('satisfied') else _s(n.get('state')) or '-'}")
            for n in s.get("needs") or []) or "-"
        # #785: delivery (ref|text|review) is what distinguishes the steps.
        # Gateway already emits it; dropping it from the default render taught
        # readers the wrong rule (validate takes prose; build needs a URL) until
        # a close refusal. Always print the key — absent → `-` — so a missing
        # field cannot look like "this step has no container".
        line = (f"  {_s(s.get('step'))} [{'M' if s.get('mandatory') else 'opt'}] "
                f"{_s(s.get('state'))} holder={_s(s.get('holder')) or '-'} "
                f"due={_s(s.get('due')) or '-'} "
                f"delivery={_s(s.get('delivery')) or '-'} needs={needs}")
        if s.get("eligible") is not None:
            line += f" eligible={', '.join(_s(e) for e in s['eligible']) or '(nobody)'}"
        if s.get("default"):            # #801: derived from live grants, not a row
            line += f" default→{_s(s['default'].get('holder')) or 'NOBODY (unstaffable)'} (provisional)"
        lines.append(line)
    if g.get("unstepped"):
        lines.append("unstepped:")
        for r in g["unstepped"]:
            outcome = f" outcome={_s(r['close_outcome'])}" if r.get("close_outcome") else ""
            lines.append(f"  #{r.get('id')} holder={_s(r.get('holder')) or '-'} "
                         f"status={_s(r.get('status'))}{outcome}")
    return "\n".join(lines)


def _move_line(x) -> str:
    """`cards move` success — plus the §4 gate's `warn` on its own line. In
    warn mode the write succeeds and this line is the only place the missing
    steps and the flip date are said."""
    line = f"card #{x.get('id')} -> {x.get('stage')}"
    if x.get("warn"):
        line += "\n" + _s(x["warn"])
    return line


_USAGE_READING_UNITS = ("window_pct", "weekly_pct", "monthly_pct", "usd")


def _parse_usage_reading(text) -> dict:
    """Card #1519: 'lane:unit=value[@resets]' -> one usage reading dict.

    read_at is stamped here (client-side, UTC ISO). Anything malformed
    raises ValueError; the caller exits 2 and sends no request."""
    if not isinstance(text, str) or ":" not in text:
        raise ValueError("--usage must be 'lane:unit=value[@resets]'")
    lane, rest = text.split(":", 1)
    lane = lane.strip()
    unit_value, at, resets = rest.partition("@")
    unit, eq, value_text = unit_value.partition("=")
    unit = unit.strip()
    value_text = value_text.strip()
    if not lane or not eq or unit not in _USAGE_READING_UNITS or not value_text:
        raise ValueError("--usage must be 'lane:unit=value[@resets]' with unit "
                         "one of " + ", ".join(_USAGE_READING_UNITS))
    if at and not resets.strip():
        raise ValueError("--usage '@' must be followed by a reset timestamp")
    try:
        value = int(value_text)
    except ValueError:
        try:
            value = float(value_text)
        except ValueError:
            raise ValueError(f"--usage value {value_text!r} is not a number") from None
    reading = {"lane": lane, "unit": unit, "value": value,
               "read_at": datetime.now(timezone.utc).isoformat()}
    if at:
        reading["window_resets_at"] = resets.strip()
    return reading


def _num(value) -> str:
    """A reading value for display: 0 is a real reading, not an absence."""
    if isinstance(value, bool) or value is None:
        return _s(value)
    if isinstance(value, (int, float)):
        return str(value)
    return _s(value)


def _format_board_usage(data: dict) -> str:
    """Card #1519: human render of GET /board/usage. A lane with no
    readings prints 'no reading'; a real zero delta prints 0."""
    lanes = data.get("lanes") or {}
    if not lanes:
        return "(no lanes)"
    lines = []
    for name in sorted(lanes):
        slot = lanes[name] or {}
        latest = slot.get("latest")
        if slot.get("state") == "no reading" or not isinstance(latest, dict):
            lines.append(f"{name}: no reading")
            continue
        line = (f"{name}: latest {_num(latest.get('value'))} {_s(latest.get('unit'))} "
                f"at {_s(latest.get('read_at'))}")
        if latest.get("window_resets_at"):
            line += f" (resets {_s(latest.get('window_resets_at'))})"
        lines.append(line)
        for d in slot.get("deltas") or []:
            lines.append(f"  delta #{d.get('obligation_id')}: "
                         f"{_num(d.get('delta'))} {_s(d.get('unit'))} "
                         f"({_num(d.get('take_value'))} -> {_num(d.get('close_value'))})")
        for t in slot.get("trend") or []:
            by_unit = ", ".join(f"{_s(u)}={_num(v)}" for u, v in
                                sorted((t.get("delta_by_unit") or {}).items()))
            lines.append(f"  trend {_s(t.get('date'))}: readings={t.get('reading_count')}"
                         + (f" delta {by_unit}" if by_unit else ""))
    return "\n".join(lines)


def _close_payload(outcome, evidence=None, evidence_json=None, *, opt_out=False,
                   usage=None) -> dict:
    """POST /board/obligations/{id}/close body (#1068): --evidence and/or
    --evidence-json, at least one. The CLI cannot know the row's stored
    accept, so it sends what it was given — the gateway requires the map
    for a JSON pass, the string everywhere else.

    Card #1277: usage is attached on every work close. When the caller does
    not pass it, it is read from this cell's transcript (or left unknown).
    #8085: supersession is a prose-only replacement record, not a work close;
    the deployed historical-supersession handler refuses usage and JSON evidence.
    """
    if outcome == "superseded":
        if evidence is None or not evidence.strip():
            raise ValueError("--outcome superseded requires nonblank prose --evidence")
        if evidence_json is not None or usage is not None:
            raise ValueError("--outcome superseded accepts prose evidence only, not usage or evidence JSON")
        return {"outcome": outcome, "evidence": redact_text(
            evidence, opt_out=opt_out, caller="board.obligations.close")}
    if evidence is None and evidence_json is None:
        raise ValueError("nothing observed — pass --evidence and/or "
                         "--evidence-json")
    if usage is None:
        from swarph_cli.commands.board_usage import read_close_usage
        usage = read_close_usage()
    p = {"outcome": outcome, "usage": usage}
    if evidence is not None:
        p["evidence"] = redact_text(evidence, opt_out=opt_out, caller="board.obligations.close")
    if evidence_json is not None:
        p["evidence_json"] = redact_value(evidence_json, opt_out=opt_out, caller="board.obligations.close")
    return p


def _validate_close_replacement(args) -> None:
    """#1925: local request shape only; replacement authority stays at the gateway."""
    if args.supersedes is not None and args.supersedes <= 0:
        raise ValueError("--supersedes must be a positive obligation id")
    if args.replacement_row is not None and args.replacement_row <= 0:
        raise ValueError("--replacement-row must be a positive obligation id")
    if args.replacement_head is not None and not re.fullmatch(r"[0-9a-fA-F]{40}", args.replacement_head):
        raise ValueError("--replacement-head must be exactly 40 hexadecimal characters")

    has_row = args.replacement_row is not None
    has_head = args.replacement_head is not None
    if args.outcome == "superseded":
        if has_row == has_head:
            raise ValueError("--outcome superseded requires exactly one of --replacement-row or --replacement-head")
        if args.usage is not None:
            raise ValueError("--usage is not allowed with --outcome superseded")
        if args.evidence_json is not None:
            raise ValueError("--evidence-json is not allowed with --outcome superseded; pass prose --evidence")
        if args.expect_status is not None:
            raise ValueError("--expect-status is not allowed with --outcome superseded")
        if args.expect_accept_sha is not None:
            raise ValueError("--expect-accept-sha is not allowed with --outcome superseded")
        if args.evidence is None or not args.evidence.strip():
            raise ValueError("--outcome superseded requires nonblank prose --evidence")
    elif has_row or has_head:
        raise ValueError("--replacement-row and --replacement-head require --outcome superseded")
    if args.supersedes is not None and args.outcome != "pass":
        raise ValueError("--supersedes requires --outcome pass")


def _obligation_taken_at(gw: str, token: str, obligation_id: int):
    """The row's taken_at, or None when the list does not show it.

    The transcript sum is bounded by this instant. Without it the close
    sends unknown rather than summing some other window."""
    status, body = _http_get_json(
        f"{gw}/board/obligations?obligation_id={obligation_id}", token)
    if not (status and 200 <= status < 300) or not isinstance(body, dict):
        return None
    for item in body.get("obligations") or []:
        if isinstance(item, dict) and item.get("id") == obligation_id:
            return item.get("taken_at")
    return None


def _amend_payload(step=None, holder=None, accept=None, hours=None,
                   needs_add=None, needs_remove=None, needs=None,
                   accept_json=None, *, opt_out=False) -> dict:
    """PATCH /board/obligations/{id}/amend body. None = not mentioned; an empty
    `holder` is a REAL value (clears → `requested`), so the test is
    `is not None`, never truthiness (#191). `needs` is the contract's signed
    spelling (§2: `+step` adds, `-step` removes) routed onto needs_add /
    needs_remove; every edge list flattens through `_step_list`. Refuses the
    empty patch locally — the gateway 400s it too, but a round trip to learn
    you said nothing is the #256 shape one hop later."""
    if accept is not None and accept_json is not None:
        raise ValueError("pass --accept or --accept-json, not both — "
                         "one check per row")
    if accept is not None:
        accept = redact_text(accept, opt_out=opt_out, caller="board.obligations")
    if accept_json is not None:
        accept_json = redact_value(accept_json, opt_out=opt_out, caller="board.obligations")
    signed = _step_list(needs)
    add = _step_list(needs_add) + [x for x in signed if not x.startswith("-")]
    rem = _step_list(needs_remove) + [x[1:] for x in signed if x.startswith("-")]
    patch = {k: v for k, v in (("step", step), ("holder", holder), ("accept", accept),
                               ("accept_json", accept_json),
                               ("hours", hours), ("needs_add", add or None),
                               ("needs_remove", rem or None)) if v is not None}
    if not patch:
        raise ValueError("nothing to amend — pass --step, --holder, --accept, --accept-json, "
                         "--hours, --needs-add and/or --needs-remove")
    return patch


def _obligation_act_line(d) -> str:
    """take / decline / amend success lines, told apart by the keys the gateway
    sends (decline carries `declined_by`, amend carries `amended`, take carries
    `close_with`). `close_with` is printed verbatim — the next act, not a
    reconstruction of it."""
    n = d.get("id"); state = _s(d.get("state")) or "-"; due = _s(d.get("due")) or "-"
    if "declined_by" in d:
        rem = ", ".join(_s(e) for e in d.get("remaining_eligible") or []) or "(nobody)"
        line = (f"#{n} declined by {_s(d.get('declined_by'))} · remaining eligible: {rem} "
                f"· state: {state}")
        if d.get("unstaffable"):
            line += ("\n  UNSTAFFABLE — every eligible holder declined; the asker or "
                     "assignee exits with `obligations close --outcome cannot_evaluate`")
        return line
    if "amended" in d:
        was = d.get("was") or {}
        fields = ", ".join(f"{_s(k)} (was: {_s(was.get(k)) or 'none'})" if k in was else _s(k)
                           for k in d.get("amended") or []) or "-"
        return f"#{n} amended: {fields} · state: {state} · due: {due}"
    return (f"#{n} {state} ({_s(d.get('holder'))}, {_s(d.get('step')) or 'unstepped'} on "
            f"#{d.get('card_id')}) · due: {due}\n  close with: {_s(d.get('close_with'))}")


# ── parser + dispatch ─────────────────────────────────────────────────────────

def _nonnegative_int(value):
    result = int(value)
    if result < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return result


class _Parser(argparse.ArgumentParser):
    """`intermixed=True` lets positionals sit on either side of options —
    `ask <id> <holder> --accept "…" "<what>"`, the pre-#591 form with an
    option between its two positionals. Plain argparse matches positionals
    per contiguous chunk, so once `holder` became optional (nargs='?') that
    argv parsed holder=None what=<holder> and left "<what>" unrecognized
    (#591 review, measured on 3.14; identical on 3.11). The re-entrancy guard
    is for 3.10-3.12, whose intermixed parser calls parse_known_args on
    itself."""

    def __init__(self, *a, intermixed=False, **kw):
        super().__init__(*a, **kw)
        self._intermixed, self._parsing = intermixed, False

    def parse_known_args(self, args=None, namespace=None):
        if not self._intermixed or self._parsing:
            return super().parse_known_args(args, namespace)
        self._parsing = True
        try:
            return self.parse_known_intermixed_args(args, namespace)
        finally:
            self._parsing = False


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="swarph board", description="Mesh board (projects + cards).")
    top = p.add_subparsers(dest="group", required=True)

    proj = top.add_parser("projects", help="board projects").add_subparsers(dest="command", required=True)
    pl = proj.add_parser("list", help="list projects"); pl.add_argument("--json", action="store_true"); _add_common(pl)
    pa = proj.add_parser("add", help="create a project")
    pa.add_argument("slug"); pa.add_argument("--title", required=True); pa.add_argument("--goal")
    pa.add_argument("--json", action="store_true"); _add_common(pa)

    cards = top.add_parser("cards", help="board cards").add_subparsers(
        dest="command", required=True, parser_class=_Parser)
    cl = cards.add_parser("list", help="list cards")
    cl.add_argument("--project"); cl.add_argument("--stage"); cl.add_argument("--assignee")
    cl.add_argument("--label", help="only cards carrying this label (exact match)")
    cl.add_argument("--search", metavar="TEXT",
                    help="only cards whose title OR body contains TEXT (case-insensitive, "
                         "matched by the gateway); prints how many cards were searched")
    cl.add_argument("--json", action="store_true"); _add_common(cl)
    cs = cards.add_parser("show", help="show one card"); cs.add_argument("id", type=int)
    cs.add_argument("--json", action="store_true"); _add_common(cs)
    ca = cards.add_parser("add", help="create a card")
    ca.add_argument("--project", required=True, help="project id or slug")
    # #650: a TITLE is the field most likely to carry a command name or code
    # identifier — the exact strings with backticks — so #458's file escape
    # hatch applies here too, not only on --body.
    add_content_args(ca, "--title", required=True,
                     noun="card title", noun_plural="titles")
    add_content_args(ca, "--body", required=False); ca.add_argument("--ai2", action="store_true")
    ca.add_argument("--priority", type=int, default=0)
    ca.add_argument("--due", default=None, metavar="DATE",
                    help="due date (YYYY-MM-DD or ISO datetime); sent as due_at")
    ca.add_argument("--label", action="append", dest="labels", metavar="LABEL",
                    help="attach a label (repeatable)")
    ca.add_argument("--json", action="store_true"); _add_common(ca)
    cm = cards.add_parser("move", help="move a card to a stage")
    cm.add_argument("--expect-stage", help="require this current card stage")
    cm.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    cm.add_argument("id", type=int); cm.add_argument("stage"); cm.add_argument("--json", action="store_true"); _add_common(cm)
    ck = cards.add_parser(
        "link",
        help="set a link key on a card (refuses to overwrite an existing different "
             "value unless --replace; #727)",
    )
    ck.add_argument("id", type=int); ck.add_argument("key"); ck.add_argument("value")
    ck.add_argument("--expect-stage", help="require this current card stage")
    ck.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    ck.add_argument(
        "--replace", action="store_true",
        help="overwrite an existing different value for this key (sends replace_links=true)",
    )
    ck.add_argument("--json", action="store_true"); _add_common(ck)
    cn = cards.add_parser("assign", help="set a card's assignee")
    cn.add_argument("--expect-stage", help="require this current card stage")
    cn.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    cn.add_argument("id", type=int); cn.add_argument("assignee"); cn.add_argument("--json", action="store_true"); _add_common(cn)
    cb = cards.add_parser("label", help="add/remove a label on a card")
    cb.add_argument("--expect-stage", help="require this current card stage")
    cb.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    cb.add_argument("action", choices=["add", "rm"])
    cb.add_argument("id", type=int); cb.add_argument("label")
    cb.add_argument("--json", action="store_true"); _add_common(cb)
    ct = cards.add_parser("thread", help="show the card's conversation (#181: a card IS a thread)")
    ct.add_argument("id", type=int)
    ct.add_argument("--limit", type=int, default=None, help="max messages (gateway caps at 1000)")
    ct.add_argument("--json", action="store_true")
    _add_common(ct)
    cy = cards.add_parser("say", help="post a message onto the card's thread")
    cy.add_argument("id", type=int)
    add_content_args(cy)
    cy.add_argument("--kind", default="fyi", help="status|question|answer|unblock|fyi")
    cy.add_argument("--to", dest="to_node", default=None,
                    help="recipient peer (default: card assignee, else project "
                         "owner_orchestrator; refused if neither resolves)")
    _add_common(cy)

    # card #1396 (#559 phase 2): the pinned dev extract. Posts through the
    # SAME thread machinery as `say` (shared `_run_cards_say` below), so the
    # recipient rules, redaction, and post-confirmation stay in one place.
    from swarph_cli.commands.dev_extract import build_parser as _de_build_parser
    _de = _de_build_parser()
    de = cards.add_parser(
        "dev-extract", help="build (+ post) a versioned bibliography for a card (#1726)",
        parents=[_de], add_help=False,
        description=_de.description)
    de.add_argument("--to", dest="to_node", default=None,
                    help="recipient peer (same defaulting as `say`)")
    _add_common(de)

    ck = cards.add_parser(
        "ask", intermixed=True,
        help="MINT an obligation on this card: name who owes what, as a ROW")
    ck.add_argument("--expect-stage", help="require this current card stage")
    ck.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    ck.add_argument("id", type=int)
    ck.add_argument("holder", nargs="?", default=None,
                    help="the peer who OWES the delivery (optional since #591: "
                         "omit it, or pass --holder, to mint a `requested` row)")
    ck.add_argument("what", help="what is owed, in one line")
    ck.add_argument("--timeout-hours", type=int, default=None,
                    help="hours until this obligation reads OVERDUE (default: none, "
                         "which means it never goes red on its own). This is not "
                         "the due-date clock; that is --hours, and it starts on take")
    ck.add_argument("--accept", default=None, metavar='"PASS = ... | FAIL = ..."',
                    help="the falsifiable check that closes this obligation "
                         "(#532). Omitting it mints an obligation that reads RED "
                         "in the sweep; a check with no FAIL branch is marked "
                         "NO-FAIL-BRANCH — 'verify it works' is not a check")
    ck.add_argument("--accept-json", default=None, metavar="'{...}'",
                    help="the structured check (#1068): '{\"pass\": [{\"id\", "
                         "\"text\"}], \"fail\": [...]}'. Mutually exclusive "
                         "with --accept; a PASS close of such a row needs "
                         "--evidence-json keyed by condition id")
    ck.add_argument("--kind", default="action", help="obligation kind (default: action)")
    # #591: the step graph. `--holder` is an OPTION with its own dest — sharing
    # the positional's dest makes `--holder me --step build "<what>"` parse
    # holder=None (the `?` positional's empty match overwrites the option).
    ck.add_argument("--step", default=None, metavar="STEP",
                    help="the menu step this row fills (build, validate, plan-review, "
                         "...). Omitting it mints an `unstepped` row that buys no gate "
                         "credit — the gateway says so on success")
    ck.add_argument("--needs", action="append", default=None, metavar="S[,S]",
                    help="explicit edges by step name (added to the menu's); repeatable, "
                         "comma lists and the contract's `+step` spelling all accepted")
    ck.add_argument("--hours", type=int, default=None,
                    help="the due-date clock in hours. Starts on take, not now. "
                         "Default is the menu step's hours. Up to 4x that value. "
                         "Not the overdue timeout (--timeout-hours)")
    ck.add_argument("--holder", dest="holder_flag", default=None, metavar="PEER|me",
                    help="who owes it: a peer (offered), `me` (open: a bound self-ask "
                         "is a take), or omit (requested: the eligible set is DM'd)")
    ck.add_argument("--done", default=None, metavar="EVIDENCE",
                    help="mint + take + close in ONE act (needs --holder me); the "
                         "container the step names — a ref, >=40 words, or a verdict")
    ck.add_argument("--task", default=None, metavar="task:<slug>",
                    help="task id, one token task:<slug> (letters, digits, dots, "
                         "underscores, hyphens). A pull-request task is "
                         "task:pr-<repo>-<digits>. pr:<repo>#<n> is refused. "
                         "Set at mint; amend cannot add it. Two live rows of one "
                         "step need different task ids. Omit it for the one live "
                         "unsplit row")
    ck.add_argument("--task-needs", action="append", dest="task_needs", default=None,
                    metavar="task:<slug>",
                    help="sibling task id on this same step (repeatable). The "
                         "gateway stores the edge and refuses a cycle")
    ck.add_argument("--json", action="store_true"); _add_common(ck)

    cf = cards.add_parser(
        "confirm-flow",
        help="#801: CONFIRM the card's derived step flow — mint every mandatory step that has "
             "no row as an OFFER to its holder (the derived default from live grants, or "
             "--holder step=peer). The gateway refuses moves into spec/plan/build until then")
    cf.add_argument("id", type=int)
    cf.add_argument("--expect-stage", help="require this current card stage")
    cf.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    cf.add_argument("--holder", action="append", default=None, metavar="STEP=PEER",
                    help="override the derived default for one step; repeatable")
    cf.add_argument("--what", default=None, help="one line used as every minted row's `what`")
    cf.add_argument("--json", action="store_true"); _add_common(cf)

    cg = cards.add_parser("graph", help="read the card's step graph (#591/#785): every menu "
                                        "step, its state, holder, due, delivery container, "
                                        "edges, eligible set")
    cg.add_argument("id", type=int)
    cg.add_argument("--json", action="store_true"); _add_common(cg)

    ch = cards.add_parser(
        "history",
        help="read a card's stage_history (#802): every stage transition with "
             "at/by, and the gate stamp where the gateway wrote one")
    ch.add_argument("id", type=int)
    ch.add_argument("--json", action="store_true"); _add_common(ch)

    cr = cards.add_parser("ready", help="flag a card ready-to-advance (move_ready) for the orchestrator")
    cr.add_argument("--expect-stage", help="require this current card stage")
    cr.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    cr.add_argument("id", type=int); cr.add_argument("--clear", action="store_true", help="unset move_ready")
    cr.add_argument("--json", action="store_true"); _add_common(cr)

    ce = cards.add_parser(
        "edit", help="edit a card's title, body, due date, project and/or "
                     "priority (#191: a correction belongs ON the card, not "
                     "only in its thread)")
    ce.add_argument("id", type=int)
    ce.add_argument("--expect-stage", help="require this current card stage")
    ce.add_argument("--expect-stage-version", type=_nonnegative_int,
                    help="require this stage-history version (prevents stale ABA moves)")
    add_content_args(ce, "--title", required=False,
                     noun="card title", noun_plural="titles")
    add_content_args(ce, "--body", required=False)
    ce.add_argument("--project", default=None, metavar="ID|SLUG",
                    help="#740: re-home a mis-filed card (orchestrator who owns BOTH projects; "
                         "the gateway refuses anyone else). Keeps the card's id, thread and links.")
    ce.add_argument("--due", default=_SENTINEL, metavar="DATE",
                    help="set due date (YYYY-MM-DD or ISO); pass empty string to clear")
    ce.add_argument("--priority", type=int, default=None, metavar="N",
                    help="re-prioritise the card. `add` has taken --priority since "
                         "#256 and `edit` did not, so a card filed at the wrong "
                         "priority could not be repriced from the CLI — the gateway "
                         "has accepted it on PATCH the whole time. Range is the "
                         "gateway's to enforce (0..13); it answers 400.")
    ce.add_argument("--json", action="store_true"); _add_common(ce)

    obl = top.add_parser(
        "obligations",
        help="card obligations — the close act (#562)").add_subparsers(
        dest="command", required=True)
    oc = obl.add_parser(
        "close",
        help="CLOSE an obligation: the DISTINCT ACT that records the check's "
             "outcome plus the evidence observed. A thread reply does NOT "
             "close an obligation (#562) — this does")
    oc.add_argument("id", type=int, help="the obligation id")
    oc.add_argument("--expect-status", help="compare persisted status; does not distinguish offered from taken")
    oc.add_argument("--expect-accept-sha", help="require this SHA-256 of the stored accept check")
    oc.add_argument("--outcome", required=True,
                    choices=("pass", "fail", "cannot_evaluate", "skipped", "superseded"),
                    help="the accept check's OUTCOME (`skipped` only on an "
                         "optional step — #591; `superseded` requires a replacement row or head)")
    oc.add_argument("--evidence", required=False, default=None,
                    help="what you OBSERVED running the check — whitespace is "
                         "refused: whitespace evidence is the vibe-close this "
                         "endpoint exists to kill")
    oc.add_argument("--supersedes", type=int, metavar="ID",
                    help="only on PASS, name the prior same-step FAIL by positive row id")
    replacements = oc.add_mutually_exclusive_group()
    replacements.add_argument("--replacement-row", type=int, metavar="ID",
                              help="only on superseded, name the replacement row by positive id")
    replacements.add_argument("--replacement-head", metavar="SHA",
                              help="only on superseded, name the replacement PR head (40 hex characters)")
    oc.add_argument("--evidence-json", default=None, metavar="'{...}'",
                    help="the per-condition evidence map (#1068): '{\"c1\": "
                         "\"...\", ...}' keyed by the row's condition ids. "
                         "Pass --evidence and/or --evidence-json; the gateway "
                         "requires what the row's stored accept demands")
    oc.add_argument("--usage", default=None, metavar="'lane:unit=value[@resets]'",
                    help="one structured usage reading (#1519), stored as "
                         "usage_at_close, e.g. 'claude-max:weekly_pct=42@2026-11-15T00:00:00Z'")
    oc.add_argument("--json", action="store_true"); _add_common(oc)

    ol = obl.add_parser(
        "list", help="list obligations — the READ half (#590): an obligation "
                     "that can be minted and closed but never read makes the "
                     "holder the only auditor")
    ol.add_argument("--status", choices=["open", "closed", "fallback_fired", "withdrawn"])
    ol.add_argument("--holder", help="only obligations this peer owes")
    ol.add_argument("--card", type=int, dest="card_id", help="only this card")
    ol.add_argument("--overdue", action="store_true",
                    help="only open obligations past their timeout")
    ol.add_argument("--json", action="store_true"); _add_common(ol)

    # #591: the row lifecycle beyond close. take = the comprehension receipt
    # (silence is not evidence); decline = an ignored offer must not be free
    # and indistinguishable from never seeing it; amend = re-plan by the asker
    # or card assignee, mint-time fields only while requested/offered.
    ot = obl.add_parser("take", help="TAKE a requested/offered obligation: the receipt "
                                     "that you read it; starts the clock")
    ot.add_argument("id", type=int, help="the obligation id")
    ot.add_argument("--expect-status", help="compare persisted status; does not distinguish offered from taken")
    ot.add_argument("--usage", default=None, metavar="'lane:unit=value[@resets]'",
                    help="one structured usage reading (#1519), stored as "
                         "usage_at_take, e.g. 'claude-max:weekly_pct=42@2026-11-15T00:00:00Z'")
    ot.add_argument("--json", action="store_true"); _add_common(ot)
    od = obl.add_parser("decline", help="DECLINE an offer: removes you from the row's "
                                        "eligible set and prints who remains")
    od.add_argument("id", type=int, help="the obligation id")
    od.add_argument("--expect-status", help="compare persisted status; does not distinguish offered from taken")
    od.add_argument("--why", required=True, help="why you decline, in one line")
    od.add_argument("--json", action="store_true"); _add_common(od)
    oa = obl.add_parser("amend", help="AMEND a row's step/holder/accept/hours/edges "
                                      "(asker or card assignee; `--step` also backfills "
                                      "a pre-v0.4 unstepped row)")
    oa.add_argument("id", type=int, help="the obligation id")
    oa.add_argument("--expect-status", help="compare persisted status; does not distinguish offered from taken")
    oa.add_argument("--step", default=None, metavar="STEP")
    oa.add_argument("--holder", default=None, metavar="PEER",
                    help="reassign; pass an empty string to clear (back to requested)")
    oa.add_argument("--accept", default=None, metavar='"PASS = ... | FAIL = ..."')
    oa.add_argument("--accept-json", default=None, metavar="'{...}'",
                    help="replace the check with a structured one (#1068); "
                         "mutually exclusive with --accept")
    oa.add_argument("--hours", type=int, default=None,
                    help="the due-date clock, starts on take, up to 4x the menu value. "
                         "Not the overdue timeout")
    oa.add_argument("--needs-add", action="append", dest="needs_add", default=None,
                    metavar="STEP", help="add an edge (repeatable)")
    oa.add_argument("--needs-remove", action="append", dest="needs_remove", default=None,
                    metavar="STEP", help="remove an edge (repeatable; asker/assignee only)")
    oa.add_argument("--needs", action="append", default=None, metavar="+STEP|-STEP",
                    help="the contract's signed spelling: `+step` adds, `-step` removes "
                         "(write the latter `--needs=-step`; a bare `-step` reads as a flag)")
    oa.add_argument("--json", action="store_true"); _add_common(oa)
    ow = obl.add_parser(
        "withdraw",
        help="WITHDRAW an untaken row (asker, card assignee, or orchestrator). "
             "A taken row is closed or declined, not withdrawn. Status becomes "
             "withdrawn, which is neither pass nor fail")
    ow.add_argument("id", type=int, help="the obligation id")
    ow.add_argument("--expect-status", help="compare persisted status; does not distinguish offered from taken")
    ow.add_argument("--reason", required=True,
                    help="why the row is withdrawn; whitespace is refused")
    ow.add_argument("--json", action="store_true"); _add_common(ow)
    orel = obl.add_parser(
        "release",
        help="RELEASE a taken row back to offered (creator, orchestrator, "
             "project owner, or the commander's SSO session). Clears the "
             "holder and the clock. Writes no outcome. A closed row is refused")
    orel.add_argument("id", type=int, help="the obligation id")
    orel.add_argument("--expect-status", help="compare persisted status; does not distinguish offered from taken")
    orel.add_argument("--reason", required=True,
                      help="why the row is released; whitespace is refused")
    orel.add_argument("--json", action="store_true"); _add_common(orel)
    sched = top.add_parser("schedules", help="host schedules snapshots (#1522)")
    sched.add_argument("--json", action="store_true"); _add_common(sched)
    cost = top.add_parser(
        "cost",
        help="tokens by job, the perfect-run rate, and cost per accepted outcome")
    cost.add_argument("--card", type=int, default=None)
    cost.add_argument("--since", default=None, metavar="DATE")
    cost.add_argument("--json", action="store_true")
    _add_common(cost)
    usage_cmd = top.add_parser(
        "usage",
        help="structured usage readings per lane (#1519): latest reading, "
             "per-row deltas, and the trend over the last days")
    usage_cmd.add_argument("--lane", default=None, help="only this lane")
    usage_cmd.add_argument("--days", type=int, default=7,
                           help="trend window in days (default 7)")
    usage_cmd.add_argument("--json", action="store_true")
    _add_common(usage_cmd)
    return p


def _out(status: int, data, ok_render, as_json: bool) -> int:
    if status and 200 <= status < 300:
        print(json.dumps(data, indent=2) if as_json else ok_render(data))
        return 0
    print(f"swarph board: gateway {status or 'unreachable'}: {data.get('detail', data)}", file=sys.stderr)
    return 1


def _resolve_project(gw: str, token: str, value) -> tuple[Optional[int], Optional[str]]:
    """(project_id, error) — passthrough numeric, else slug→id via GET /board/projects."""
    if value is None or str(value).isdigit():
        return (int(value) if value is not None else None), None
    st, d = _http_get_json(f"{gw}/board/projects", token)
    if not (st and 200 <= st < 300):
        return None, f"cannot list projects to resolve {value!r}: {d.get('detail', d)}"
    pid = _project_ref_to_id(value, d if isinstance(d, list) else d.get("projects", []))
    return (pid, None) if pid is not None else (None, f"unknown project slug {value!r}")


def _run_dev_extract(args, gw, token, self_name, aj, *, snapshot=None):
    # card #1396 (#559 phase 2). Name-token source: --symbol, else
    # the card's own title+body; --path selects by file path.
    # Post target: --card (via the shared `say` path) unless
    # --print-only (print nothing-posted) or no --card (print only).
    from swarph_cli.commands import dev_extract as _de_mod
    card = snapshot
    gw_unreachable = False
    if args.card is not None and snapshot is None:
        try:
            st, card = _http_get_json(
                f"{gw}/board/cards/{args.card}", token)
        except Exception as exc:
            st, card = 0, {"detail": str(exc)}
        if st == 0:
            gw_unreachable = True
        if st != 200:
            if not args.symbol and not args.path:
                _why = ("gateway unreachable"
                        if gw_unreachable else
                        f"cannot read card #{args.card}: "
                        f"{card.get('detail', card)}")
                print(f"swarph board cards dev-extract: {_why}",
                      file=sys.stderr)
                return 1
            card = None
    explicit = list(args.symbol or [])
    mined = _de_mod.extract_card_tokens(card) if card else []
    tokens = explicit + [t for t in mined if t not in explicit]
    paths = list(args.path or [])
    no_tokens_note = None
    if not tokens and not paths:
        if card is None:
            print("swarph board cards dev-extract: no --symbol/--path "
                  "and no readable --card to mine tokens from",
                  file=sys.stderr)
            return 2
        # card #1410: a READABLE card with no minable tokens is a
        # normal (empty) extract, not an error — exit 0 with its own
        # plain line. A truly UNREADABLE card keeps the error path
        # above (exit 1, cannot read card).
        no_tokens_note = f"card #{args.card}: no symbols to look up"
    # card #1410: the card's board project slug resolves the same
    # way as every other card-artifact project read (card row
    # carries project_id; the slug lives on GET /board/projects,
    # matched by id). Unresolvable -> None -> public only.
    posting = args.card is not None and not args.print_only
    post_safe = posting
    proj_slug = None
    if card:
        try:
            _pst, _pdata = _http_get_json(
                f"{gw.rstrip('/')}/board/projects", token)
            _rows = (_pdata if isinstance(_pdata, list)
                     else (_pdata or {}).get("projects", []))
            if _pst and 200 <= _pst < 300:
                resolve = (_de_mod.posted_project_slug if posting else _de_mod.card_project_slug)
                proj_slug = resolve(card, _rows)
        except Exception:
            proj_slug = None
    # card #1410 rework: entitlement resolves ONCE per run — the
    # runner's OWN direct execute grant on the card's project
    # (GET /peers/{peer}/grants, direct row only), or public only.
    # Posting keeps the same entitlement and projects private hits to locations.
    runner_name, runner_source = _resolve_self_with_source(
        args.self_name)
    entitled, _lvl, _via, _state = (False, None, None, "unavailable")
    if card is not None and proj_slug:
        entitled, _lvl, _via, _state = _dev_extract_entitlement(
            gw, token, runner_name, proj_slug)
    privacy_line = _dev_extract_privacy_line(
        card, proj_slug, entitled, _lvl, _via, _state,
        runner=runner_name, source=runner_source,
        gw_unreachable=gw_unreachable)
    ex = _de_mod.build_extract(
        tokens=tokens, index_path=args.index,
        fed_report=args.fed_report, structurizr_ws=args.structurizr_ws,
        card=card, paths=paths, project_slug=proj_slug,
        entitled=entitled, public_metadata_only=post_safe,
        card_allowlist_path=(_de_mod.DEFAULT_POST_ALLOWLIST if post_safe
                             else _de_mod.DEFAULT_CARD_ALLOWLIST))
    bibliography = None
    if card is not None:
        from swarph_cli.commands import dev_bibliography as bib

        def read_source(path):
            try:
                status, data = _http_get_json(f"{gw.rstrip('/')}{path}", token)
            except (OSError, ValueError):
                raise bib.Unavailable("gateway reply unreadable") from None
            if status != 200:
                raise bib.Unavailable(f"gateway HTTP {status}" if status
                                      else "gateway unreachable")
            return data

        thread_url = _thread_url("", args.card, limit=bib.HISTORY_LIMIT)
        bibliography = bib.collect(card, read_source, thread_url, post_safe=post_safe,
                                   targets=[*explicit, *paths], automatic=snapshot is not None)
        ex["bibliography"] = bibliography
    if getattr(args, "json", False):
        # card #1396: redact WITHHELD registry entries (no private
        # paths/index times in machine-readable output). The
        # no-tokens notice goes to stderr so stdout stays parseable —
        # and so does the privacy line. A posting-shaped run
        # (--card without --print-only) builds post-safe: the
        # withheld set is count-only even in --json.
        if no_tokens_note:
            print(no_tokens_note, file=sys.stderr)
        print(privacy_line, file=sys.stderr)
        payload = _de_mod.redact_for_json(ex, post_safe=post_safe)
        if bibliography is not None:
            payload = bib.redact_json(payload)
        print(json.dumps(payload, indent=2, default=str))
        return 0
    if posting and not (bibliography and bibliography["version"] is not None):
        reason = (bibliography["version_unavailable"] if bibliography
                  else "card unavailable")
        print(f"dev-extract: cannot verify bibliography version: {reason}; "
              "nothing posted", file=sys.stderr)
        return 1
    body = _de_mod.render(ex, max_lines=args.max_lines,
                          post_safe=post_safe, citations=bibliography is not None,
                          as_of=bibliography["as_of"] if bibliography else None)
    if bibliography is not None:
        body = bib.render(body, bibliography)
    if args.print_only or args.card is None:
        if no_tokens_note:
            print(no_tokens_note)
        print(privacy_line)
        print(body, end="")
        return 0

    def check_version():
        # Old, unkeyed headings predate the gateway's uniqueness index.
        # New concurrent posts are arbitrated by the keyed POST, not this GET.
        try:
            version = bibliography["version"]
            if "body_version" not in card:
                bib.next_version(read_source, thread_url, expected=version)
            elif bib.has_edition(read_source, thread_url, version):
                raise _EditionAlreadyPosted
        except bib.Unavailable as exc:
            return f"cannot verify bibliography version: {exc}"
        return None

    print(privacy_line)
    try:
        return _run_cards_say(
            gw, token, self_name, args.card, body, "fyi",
            args.to_node, aj, opt_out=getattr(args, "no_redact", False),
            verb="dev-extract", pre_post_check=check_version, card_snapshot=card,
            idempotency_key=f"bibliography:v{bibliography['version']}")
    except _EditionAlreadyPosted:
        print(f"bibliography v{bibliography['version']} already posted")
        return 0
    except _GuardedPostUnavailable:
        if snapshot is not None:
            raise
        print("dev-extract: guarded card posts unavailable; nothing posted", file=sys.stderr)
        return 1


class _EditionAlreadyPosted(Exception):
    pass


def _auto_bibliography(card, gw, token, self_name):
    """The card is already committed. Never change its exit status or JSON stdout."""
    reason = "could not collect or post bibliography"
    try:
        from swarph_cli.commands import dev_extract
        if (type(card.get("body_version")) is not int or card["body_version"] < 1
                or not all(k in card for k in ("id", "project_id", "title", "body", "thread_uuid"))):
            reason = "gateway returned no versioned card snapshot"
        else:
            args = dev_extract.build_parser().parse_args(["--card", str(card["id"])])
            args.to_node, args.self_name = None, self_name
            with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
                if _run_dev_extract(args, gw, token, self_name, False, snapshot=card) == 0:
                    return
    except _GuardedPostUnavailable:
        reason = "gateway does not support guarded card posts"
    except Exception:
        # Do not echo source text, paths, or HTTP error bodies into the card write's output.
        pass
    print(f"swarph board: card saved; bibliography skipped: {reason}", file=sys.stderr)


def run_board(argv: list[str]) -> int:
    # `merge-check` is dispatched BEFORE token resolution on purpose: it reads a card
    # JSON and queries gh, and needs no gateway token. Requiring one would make the
    # dry-run unusable on exactly the cells that hold a GitHub credential but no board
    # token (card #137).
    if argv and argv[0] == "merge-check":
        from swarph_cli.commands.board_merge_check import run_board_merge_check
        return run_board_merge_check(argv[1:])
    args = _build_parser().parse_args(argv)
    if args.group == "obligations" and args.command == "close":
        # Reject invalid replacement shapes before token resolution or the
        # usage-window GET. The gateway still decides who may close what.
        try:
            _validate_close_replacement(args)
        except ValueError as exc:
            print(f"swarph board obligations close: {exc}", file=sys.stderr)
            return 2
    try:
        self_name = _resolve_self_name(args.self_name)
        token = _resolve_token(self_name, args.token_file)
    except RuntimeError as exc:
        print(f"swarph board: {exc}", file=sys.stderr)
        return 1
    gw = args.gateway.rstrip("/")
    aj = getattr(args, "json", False)

    if args.group == "projects":
        if args.command == "list":
            st, d = _http_get_json(f"{gw}/board/projects", token)
            return _out(st, d, _format_projects, aj)
        if args.command == "add":
            st, d = _post_json(f"{gw}/board/projects", _project_add_payload(self_name, args.slug, args.title, goal=args.goal, opt_out=getattr(args, "no_redact", False)), token)
            return _out(st, d, lambda x: f"created project #{x.get('id')} ({x.get('slug')})", aj)

    if args.group == "schedules":
        st, d = _http_get_json(f"{gw}/board/schedules", token)
        return _out(st, d, _format_schedules, aj)

    if args.group == "cost":
        from swarph_cli.commands.board_cost import format_cost
        query = []
        if getattr(args, "card", None) is not None:
            query.append(f"card={args.card}")
        if getattr(args, "since", None):
            query.append("since=" + args.since)
        url = f"{gw}/board/cost" + (("?" + "&".join(query)) if query else "")
        st, d = _http_get_json(url, token)
        rates = None
        if st and 200 <= st < 300:
            try:
                from swarph_shared.llm_cost import fetch_price_base
                rates = fetch_price_base()
            except Exception:
                rates = None
        return _out(st, d, lambda body: format_cost(body, rates), aj)

    if args.group == "usage":
        query = [f"days={args.days}"]
        if getattr(args, "lane", None):
            query.append("lane=" + urllib.parse.quote(args.lane, safe=""))
        st, d = _http_get_json(f"{gw}/board/usage?" + "&".join(query), token)
        return _out(st, d, _format_board_usage, aj)

    if args.group == "obligations":
        expected = ({"expect_status": args.expect_status}
                    if getattr(args, "expect_status", None) is not None else {})
        if args.command == "close":
            # #562's CLI half: the explicit close act. The gateway guards the
            # identity (holder, creator, or board orchestrator) and refuses a
            # second close; the CLI's job is to refuse what it can see —
            # whitespace evidence, invalid JSON, neither evidence — and to
            # propagate the gateway's refusals with their detail intact.
            evidence = args.evidence
            if evidence is not None and not evidence.strip():
                print("swarph board obligations close: --evidence is "
                      "whitespace-only — the close act records what you "
                      "OBSERVED, and nothing was observed", file=sys.stderr)
                return 2
            try:
                usage_reading = (_parse_usage_reading(args.usage)
                                 if getattr(args, "usage", None) is not None else None)
            except ValueError as exc:
                print(f"swarph board obligations close: {exc}", file=sys.stderr)
                return 2
            try:
                if args.outcome == "superseded":
                    # The historical linkage request is deliberately free of
                    # work-close usage (including null); no usage-window GET.
                    payload = _close_payload(args.outcome, evidence,
                                             opt_out=getattr(args, "no_redact", False))
                else:
                    evidence_json = (_json_flag("--evidence-json", args.evidence_json)
                                     if args.evidence_json is not None else None)
                    taken_at = _obligation_taken_at(gw, token, args.id)
                    from swarph_cli.commands.board_usage import read_close_usage
                    usage = read_close_usage(agent=self_name, taken_at=taken_at)
                    payload = _close_payload(args.outcome, evidence, evidence_json,
                                             opt_out=getattr(args, "no_redact", False),
                                             usage=usage)
                    if usage_reading is not None:
                        payload["usage"] = usage_reading
                payload.update(expected)
                if args.expect_accept_sha is not None:
                    payload["expect_accept_sha256"] = args.expect_accept_sha
                for key in ("supersedes", "replacement_row", "replacement_head"):
                    value = getattr(args, key)
                    if value is not None:
                        payload[key] = value
            except ValueError as exc:
                print(f"swarph board obligations close: {exc}", file=sys.stderr)
                return 2
            st, d = _post_json(
                f"{gw}/board/obligations/{args.id}/close", payload, token)
            if st < 200 or st >= 300:
                detail = d.get("detail", d) if isinstance(d, dict) else d
                print(f"swarph board obligations close: gateway {st}: {_s(detail)}",
                      file=sys.stderr)
                return 1
            if aj:
                print(json.dumps(d, indent=2))
            else:
                print(f"obligation #{_s(d.get('id', args.id))} CLOSED by "
                      f"{_s(d.get('closed_by', self_name))} — outcome: "
                      f"{_s(d.get('close_outcome', args.outcome))}")
            return 0
        if args.command == "list":
            st, d = _http_get_json(
                _obligations_list_url(gw, status=args.status, holder=args.holder,
                                      card_id=args.card_id, overdue=args.overdue),
                token)
            return _out(st, d, _format_obligations, aj)
        if args.command == "take":
            try:
                reading = (_parse_usage_reading(args.usage)
                           if getattr(args, "usage", None) is not None else None)
            except ValueError as exc:
                print(f"swarph board obligations take: {exc}", file=sys.stderr)
                return 2
            body = {**expected, **({"usage": reading} if reading is not None else {})}
            st, d = _post_json(f"{gw}/board/obligations/{args.id}/take", body, token)
            return _out(st, d, _obligation_act_line, aj)
        if args.command == "decline":
            why = redact_text(args.why, opt_out=getattr(args, "no_redact", False), caller="board.obligations")
            st, d = _post_json(f"{gw}/board/obligations/{args.id}/decline",
                               {"why": why, **expected}, token)
            return _out(st, d, _obligation_act_line, aj)
        if args.command == "amend":
            try:
                accept_json = (_json_flag("--accept-json", args.accept_json)
                               if args.accept_json is not None else None)
                patch = _amend_payload(step=args.step, holder=args.holder,
                                       accept=args.accept, hours=args.hours,
                                       needs_add=args.needs_add,
                                       needs_remove=args.needs_remove, needs=args.needs,
                                       accept_json=accept_json,
                                       opt_out=getattr(args, "no_redact", False))
            except ValueError as exc:
                print(f"swarph board obligations amend: {exc}", file=sys.stderr)
                return 2
            st, d = _patch_json(f"{gw}/board/obligations/{args.id}/amend", {**patch, **expected}, token)
            return _out(st, d, _obligation_act_line, aj)
        if args.command == "withdraw":
            reason = args.reason
            if not reason.strip():
                print("swarph board obligations withdraw: --reason is "
                      "whitespace-only", file=sys.stderr)
                return 2
            reason = redact_text(reason, opt_out=getattr(args, "no_redact", False), caller="board.obligations")
            st, d = _post_json(
                f"{gw}/board/obligations/{args.id}/withdraw",
                {"reason": reason, **expected}, token)
            return _out(st, d, lambda x: (
                f"obligation #{_s(x.get('id', args.id))} WITHDRAWN by "
                f"{_s(x.get('closed_by', self_name))}"
                + (f" task {_s(x.get('task'))}" if x.get("task") else "")
            ), aj)
        if args.command == "release":
            reason = args.reason
            if not reason.strip():
                print("swarph board obligations release: --reason is "
                      "whitespace-only", file=sys.stderr)
                return 2
            reason = redact_text(reason, opt_out=getattr(args, "no_redact", False), caller="board.obligations")
            st, d = _post_json(
                f"{gw}/board/obligations/{args.id}/release",
                {"reason": reason, **expected}, token)
            return _out(st, d, lambda x: (
                f"obligation #{_s(x.get('id', args.id))} RELEASED "
                f"state={_s(x.get('state', 'offered'))} "
                f"holder={_s(x.get('holder'))}"
            ), aj)

    if args.group == "cards":
        expected = ({"expect_stage": args.expect_stage}
                    if getattr(args, "expect_stage", None) is not None else {})
        if getattr(args, "expect_stage_version", None) is not None:
            expected["expect_stage_version"] = args.expect_stage_version
        if args.command == "list":
            pid, err = _resolve_project(gw, token, args.project)
            if err:
                print(f"swarph board: {err}", file=sys.stderr)
                return 1
            st, d = _http_get_json(_cards_list_url(gw, project=pid, stage=args.stage,
                                                   assignee=args.assignee,
                                                   label=getattr(args, "label", None),
                                                   search=args.search), token)
            if (args.search is not None and st and 200 <= st < 300
                    and not (isinstance(d, dict) and "searched" in d)):
                # A gateway older than #931 ignores q and returns EVERY card.
                print("swarph board: the gateway ignored --search (its reply has no "
                      "`searched` count), so this list is NOT filtered; refusing to "
                      "show it as a search result", file=sys.stderr)
                return 1
            return _out(st, d, _format_cards, aj)
        if args.command == "show":
            st, d = _http_get_json(f"{gw}/board/cards/{args.id}", token)
            return _out(st, d, _format_card, aj)
        if args.command == "add":
            if args.title == "-" and args.body == "-":
                # Two stdin readers, one stdin: the second read gets "", and ""
                # is a REAL value (it clears) — refuse rather than post a
                # titleless card that reports success (#256's class).
                print("swarph board cards add: only one field can read stdin — "
                      "pass the other as --title-file/--body-file", file=sys.stderr)
                return 1
            try:
                body = resolve_content(args.body, getattr(args, "body_file", None), "--body")
                title = resolve_content(args.title, getattr(args, "title_file", None), "--title")
            except ContentError as exc:
                print(f"swarph board cards add: {exc}", file=sys.stderr)
                return 1
            if title is not None:
                # A title is a one-line field; a body is not. Strip the single
                # trailing newline an editor or `echo` appends to a title file —
                # byte-identical is --body's contract, not --title's.
                title = title.removesuffix("\n")
            pid, err = _resolve_project(gw, token, args.project)
            if err or pid is None:
                print(f"swarph board: {err or 'project required'}", file=sys.stderr)
                return 1
            st, d = _post_json(f"{gw}/board/cards", _card_add_payload(
                self_name, pid, title, body=body, ai2=args.ai2,
                priority=args.priority, labels=getattr(args, "labels", None),
                due_at=args.due, opt_out=getattr(args, "no_redact", False)), token)
            if st and 200 <= st < 300:
                _auto_bibliography(d, gw, token, self_name)
            return _out(st, d, lambda x: f"created card #{x.get('id')} [{x.get('stage')}] (stage defaults to proposed — use `cards move` to advance)", aj)
        if args.command == "label":
            # READ the current set before replacing it. If the GET fails we must
            # NOT write — a PATCH built on a failed read would silently CLOBBER
            # every other label on the card. Refuse loudly instead.
            st, cur = _http_get_json(f"{gw}/board/cards/{args.id}", token)
            if st != 200 or not isinstance(cur, dict):
                print(f"swarph board: cannot read card #{args.id} to modify its "
                      f"labels (HTTP {st}) — refusing to write, a replacement built "
                      f"on a failed read would drop the card's other labels",
                      file=sys.stderr)
                return 1
            new = _apply_label(cur.get("labels") or [], args.action, args.label)
            st, d = _patch_json(f"{gw}/board/cards/{args.id}",
                                {"actor": self_name, "labels": new, **expected}, token)
            return _out(st, d, lambda x: f"card #{x.get('id')} labels -> "
                                         f"{', '.join(x.get('labels') or []) or '(none)'}", aj)
        if args.command == "move":
            st, d = _patch_json(f"{gw}/board/cards/{args.id}", {"actor": self_name, "stage": args.stage, **expected}, token)
            return _out(st, d, _move_line, aj)
        if args.command == "assign":
            st, d = _patch_json(f"{gw}/board/cards/{args.id}", {"actor": self_name, "assignee": args.assignee, **expected}, token)
            return _out(st, d, lambda x: f"card #{x.get('id')} assignee -> {x.get('assignee')}", aj)
        if args.command == "edit":
            if args.title == "-" and args.body == "-":
                # As in `add`: two stdin readers, one stdin — and on edit the
                # drained second read is "", which CLEARS the stored title
                # while the CLI prints success.
                print("swarph board cards edit: only one field can read stdin — "
                      "pass the other as --title-file/--body-file", file=sys.stderr)
                return 1
            try:
                body_text = resolve_content(args.body, getattr(args, "body_file", None), "--body")
                title_text = resolve_content(args.title, getattr(args, "title_file", None), "--title")
            except ContentError as exc:
                print(f"swarph board cards edit: {exc}", file=sys.stderr)
                return 1
            if title_text is not None:
                title_text = title_text.removesuffix("\n")  # one-line field; see add
            project_id = None
            if getattr(args, "project", None) is not None:
                project_id, perr = _resolve_project(gw, token, args.project)
                if perr or project_id is None:
                    print(f"swarph board cards edit: --project {args.project!r}: "
                          f"{perr or 'unknown project'}", file=sys.stderr)
                    return 1
            try:
                patch = _card_edit_payload(
                    self_name, title_text, body_text, due_at=args.due,
                    project_id=project_id, priority=args.priority,
                    opt_out=getattr(args, "no_redact", False))
            except ValueError as exc:
                print(f"swarph board cards edit: {exc}", file=sys.stderr)
                return 2
            # READ BEFORE WRITE, and REFUSE if either the read or the capture
            # fails. This mirrors `label`'s read-modify-write guard for a
            # different reason: there the failed read would clobber the other
            # labels; here it would destroy text nothing can recover (#596).
            st_cur, cur = _http_get_json(f"{gw}/board/cards/{args.id}", token)
            if st_cur != 200 or not isinstance(cur, dict):
                print(f"swarph board cards edit: cannot read card #{args.id} "
                      f"before editing (HTTP {st_cur}) — refusing to write. The "
                      f"gateway keeps NO recoverable copy of a replaced body "
                      f"(#596), so an edit whose pre-image was not captured is "
                      f"an unrecoverable one", file=sys.stderr)
                return 1
            try:
                pre = _write_card_preimage(self_name, gw, args.id, cur, patch,
                                           opt_out=getattr(args, "no_redact", False))
            except OSError as exc:
                print(f"swarph board cards edit: cannot write the pre-image log "
                      f"({exc}) — refusing to write, for the same reason: the "
                      f"replaced text would exist nowhere (#596)", file=sys.stderr)
                return 1
            st, d = _patch_json(f"{gw}/board/cards/{args.id}", {**patch, **expected}, token)
            if (st and 200 <= st < 300 and "body" in patch
                    and d.get("body_changed", patch["body"] != cur.get("body"))):
                _auto_bibliography(d, gw, token, self_name)
            # Surface body_version: it is the latch every verdict stamp keys on
            # (#199), so an edit that re-opens reviewed work is visible in the
            # success line, not only in a later audit.
            return _out(st, d, lambda x: f"card #{x.get('id')} edited "
                                         f"(body_version={x.get('body_version')}; "
                                         f"pre-image {pre})", aj)
        if args.command == "thread":
            st, d = _http_get_json(_thread_url(gw, args.id, limit=args.limit), token)
            # NO special-casing of 403/409. `_out` already returns 1 and prints the
            # gateway's `detail` verbatim for every non-2xx, so the refusal reaches
            # the operator intact — a 409 ("predates #181a") and a 403 ("not
            # readable") are never rendered as an empty thread.
            # >>> A HAND-WRITTEN BRANCH HERE WAS DELETED: it re-printed the same
            # detail under a different prefix, carried a comment asserting it
            # prevented a flattening `_out` never did, and a mutation that removed
            # it PASSED ALL 15 TESTS — the definition of a code path doing nothing.
            # Reading it would not have found that; mutating it did. <<<
            return _out(st, d, _format_thread, aj)
        if args.command == "ask":
            # >>> THE ASK IS THE MINT. <<< #307 requirement (2): the expectation must
            # be created BY THE ACT of asking, or it is one more thing to remember and
            # decays exactly like the prose it replaces. So there is no separate
            # "record an obligation" verb, deliberately — this posts the request AND
            # the row in one gateway call, or neither.
            if args.holder is not None and args.holder_flag is not None:
                print("swarph board cards ask: holder given twice (positional and "
                       "--holder) — pass one", file=sys.stderr)
                return 2
            holder = args.holder_flag or args.holder
            if holder is None and args.step is None:
                # The gateway 400s this too ("a holder-less ask needs --step"),
                # but the likeliest cause is the pre-#591 form with "<what>"
                # forgotten — `ask 20 lab-ovh --accept …` parses what='lab-ovh'
                # — and only the CLI can name that.
                print(f"swarph board cards ask: no holder and no --step — pass --step S "
                      f"(the step's eligible set is asked) or a holder (--holder P|me, "
                      f"or positional). If {args.what!r} was meant as the holder, the "
                      f"\"<what>\" text is missing", file=sys.stderr)
                return 2
            try:
                accept_json = (_json_flag("--accept-json", args.accept_json)
                               if args.accept_json is not None else None)
                body = _ask_payload(self_name, args.what, holder=holder,
                                    step=args.step, needs=args.needs, hours=args.hours,
                                    done=args.done, accept=args.accept,
                                    accept_json=accept_json, kind=args.kind,
                                    timeout_hours=args.timeout_hours,
                                    task=args.task, task_needs=args.task_needs,
                                    opt_out=getattr(args, "no_redact", False))
            except ValueError as exc:
                print(f"swarph board cards ask: {exc}", file=sys.stderr)
                return 2
            st, d = _post_json(f"{gw}/board/cards/{args.id}/ask", {**body, **expected}, token)
            return _out(st, d, _ask_line, args.json)
        if args.command == "confirm-flow":
            try:
                body = _confirm_flow_payload(self_name, args.holder, args.what,
                                            opt_out=getattr(args, "no_redact", False))
            except ValueError as e:
                print(f"swarph board cards confirm-flow: {e}", file=sys.stderr)
                return 2
            st, d = _post_json(f"{gw}/board/cards/{args.id}/flow/confirm", {**body, **expected}, token)
            return _out(st, d, _confirm_flow_line, args.json)
        if args.command == "graph":
            st, d = _http_get_json(f"{gw}/board/cards/{args.id}/graph", token)
            return _out(st, d, _format_graph, aj)
        if args.command == "history":
            st, d = _http_get_json(f"{gw}/board/cards/{args.id}", token)
            return _out(st, d, _format_stage_history, aj)
        if args.command == "say":
            try:
                content = resolve_content(args.content, getattr(args, "content_file", None))
            except ContentError as exc:
                print(f"swarph board cards say: {exc}", file=sys.stderr)
                return 1
            return _run_cards_say(
                gw, token, self_name, args.id, content, args.kind,
                args.to_node, aj, opt_out=getattr(args, "no_redact", False))
        if args.command == "dev-extract":
            return _run_dev_extract(args, gw, token, self_name, aj)
        if args.command == "ready":
            st, d = _patch_json(f"{gw}/board/cards/{args.id}", {"actor": self_name, "move_ready": not args.clear, **expected}, token)
            return _out(st, d, lambda x: f"card #{x.get('id')} move_ready -> {x.get('move_ready')}", aj)
        if args.command == "link":
            # #727: do NOT locally merge-then-PATCH the whole dict — that was a
            # second writer of the silent clobber. Send the single key; the
            # gateway refuses a conflicting value unless replace_links=true.
            body = _link_patch_body(
                self_name, args.key, args.value, replace=bool(args.replace),
            )
            st, d = _patch_json(f"{gw}/board/cards/{args.id}", {**body, **expected}, token)
            return _out(st, d, lambda x: f"card #{x.get('id')} link {args.key}={args.value}", aj)

    print("swarph board: unknown subcommand", file=sys.stderr)
    return 1
