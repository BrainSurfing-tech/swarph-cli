"""Local bibliography sources for the card-scoped dev-extract (#1726)."""

import json
import re
import unicodedata
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path

from swarph_cli.commands import timeline
from swarph_cli.commands.codegraph import _tokens
from swarph_cli.commands.dev_extract import ROW_LIMIT, _one_line, _parse_instant
from swarph_cli.commands.okf_links import parse_okf_links
from swarph_cli.redact import redact_text

HISTORY_LIMIT = 1000
_HEADING = re.compile(r"(?:# )?bibliography v[1-9][0-9]*")
_CARD_LINK = re.compile(r"(?:^|\s)(?:card:)?#([0-9]+)\b|/board/cards/([0-9]+)\b")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# One value per line. A second value or a [[link]] would silently match nothing: refuse it.
_RULE = re.compile(r"(?:name:\s*(?P<name>(?!\[\[)[^\s#]\S*)|tag:\s*(?P<tag>[^\W_][\w./-]*)"
                   r"|word:\s*(?P<word>[^\W_][\w./-]*))(?:\s+#.*)?")
_TAG = re.compile(r"#[\w./-]+|(?<!\[)\[[^\[\]]+\]")  # "#tag" or "[tag]", not "[[link]]"


class Unavailable(Exception):
    pass


def _clean(text, limit=240):
    return _one_line(redact_text(_CTRL.sub("", str(text)), caller="dev-extract") or "", limit)


def _rows(payload, key):
    if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
        raise Unavailable(f"gateway did not return {key}")
    if any(not isinstance(row, dict) for row in payload[key]):
        raise Unavailable(f"gateway returned invalid {key} rows")
    return payload[key]


def _history(read, thread_url):
    posts = _rows(read(thread_url), "messages")
    if len(posts) >= HISTORY_LIMIT:
        raise Unavailable("card thread reached the gateway history limit")
    if any(not isinstance(post.get("content"), str) for post in posts):
        raise Unavailable("card thread has unreadable message content")
    return posts


def _headings(posts):
    return [post["content"].partition("\n")[0].strip() for post in posts]


def has_edition(read, thread_url, version):
    heading = f"bibliography v{version}"
    return any(line in (heading, f"# {heading}") for line in _headings(_history(read, thread_url)))


def next_version(read, thread_url, *, expected=None):
    headings = _headings(_history(read, thread_url))
    version = 1 + sum(bool(_HEADING.fullmatch(line)) for line in headings)
    if expected is not None:
        heading = f"bibliography v{expected}"
        if heading in headings or f"# {heading}" in headings:
            raise Unavailable(f"{heading} is already posted")
        if version != expected:
            raise Unavailable(f"bibliography version changed from v{expected} to v{version}")
    return version


def _lifetime(card, now):
    start = _parse_instant(card.get("created_at"))
    end = now
    if card.get("stage") == "done":
        done = [_parse_instant(step.get("at")) for step in (card.get("stage_history") or [])
                if isinstance(step, dict) and step.get("stage") == "done"]
        end = next((when for when in reversed(done) if when is not None), None)
    if start is None or end is None or end < start:
        return None
    return start, end


def _links(card):
    return {int(left or right) for value in (card.get("links") or {}).values()
            if isinstance(value, str) for left, right in _CARD_LINK.findall(value)}


def _board_section(card, read, as_of, post_safe, terms):
    withheld = set()

    def entries():
        links = _links(card)
        ranked = []
        for row in _rows(read("/board/cards"), "cards"):
            ident = row.get("id")
            if type(ident) is not int or ident == card["id"]:
                continue
            linked = ident in links or card["id"] in _links(row)
            other_project = (card.get("project_id") is None
                             or row.get("project_id") != card["project_id"])
            # A hidden title/body must not influence public ranks or counts.
            if post_safe and other_project:
                if linked:
                    withheld.add(ident)
                continue
            score = len(terms.intersection(_tokens(f"{row.get('title') or ''} {row.get('body') or ''}")))
            if linked or score:
                ranked.append((linked, score, ident, row, other_project))
        for _, _, ident, row, other_project in sorted(ranked, key=lambda r: r[:3], reverse=True):
            obligations = row.get("open_obligations")
            if obligations is None:
                opened = "unavailable"
            elif not obligations:
                opened = "floor 0"
            else:
                opened = ", ".join(f"#{r['id']}" for r in obligations[:ROW_LIMIT])
                if len(obligations) > ROW_LIMIT:
                    opened += f" (+{len(obligations) - ROW_LIMIT} more)"
            access = " (other project; visible under runner grants)" if other_project else ""
            yield (f"card:#{ident}", f"{_clean(row.get('title') or '(untitled)')} "
                   f"· stage={_clean(row.get('stage') or 'unknown', 24)} · open rows: {opened}{access}")

    section = _section("board", as_of, entries)
    if withheld and "unavailable" not in section:
        section["withheld_count"] = len(withheld)
    return section


def _fold(text):
    return unicodedata.normalize("NFKC", _CTRL.sub("", text)).casefold()


def _words(text):
    return " " + " ".join(re.findall(r"[^\W_]+", text)) + " "


def _client_rules(post_safe):
    """The owner's rules for client data (#2094), each as (kind, glob).

    They stay beside the private timeline: this repository is public.
    """
    path = Path(timeline._timeline_path()).with_name("CLIENT-DATA")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        if not post_safe:
            return []
        raise Unavailable("CLIENT-DATA file is missing") from None
    except (OSError, UnicodeDecodeError):
        raise Unavailable("CLIENT-DATA file is unreadable") from None
    rules = []
    for number, line in enumerate(map(str.strip, lines), 1):
        if not line or line.startswith("#"):
            continue
        rule = _RULE.fullmatch(line)
        if rule is None:
            raise Unavailable(f"CLIENT-DATA line {number} is not understood")
        kind = rule.lastgroup
        value = _fold(rule[kind])
        rules.append((kind, value.removesuffix(".md") if kind == "name" else f"*{_words(value)}*"))
    if not rules:
        raise Unavailable("CLIENT-DATA file has no rule")
    return rules


def _is_client_data(rules, names, text):
    text = _fold(text)
    names = [_fold(name).removesuffix(".md") for name in names]
    found = {"name": names + [name.rpartition("/")[2] for name in names],
             "tag": [_words(tag) for tag in _TAG.findall(text)],
             "word": [_words(text)]}
    return any(fnmatchcase(item, glob) for kind, glob in rules for item in found[kind])


def _timeline_entries(lifetime, terms, *, relevant_only, post_safe):
    try:
        entries = timeline.load_entries(timeline._timeline_path())
    except FileNotFoundError:
        raise Unavailable("timeline file is missing") from None
    rules = _client_rules(post_safe)
    start, end = lifetime
    ranked = []
    for entry in reversed(entries):
        if entry.ts > end:
            continue
        score = len(terms.intersection(_tokens(entry.text)))
        # Older context matters to a new card; unrelated history before it doesn't.
        if score or (not relevant_only and start <= entry.ts):
            ranked.append((score, entry))
    for _, entry in sorted(ranked, key=lambda r: r[0], reverse=True):
        # The citation key can print the cell, so its name is checked too.
        if _is_client_data(rules, entry.links, f"{entry.cell} {entry.text}"):
            yield None
            continue
        when = entry.ts.astimezone(timezone.utc)
        if entry.links:
            key = f"tl:{when.date()}/{entry.links[0]}"
        else:
            key = f"tl:{when.strftime('%Y-%m-%dT%H:%MZ')}/{entry.cell}"
        yield key, _clean(entry.text)


def _thread_entries(card, lifetime, posts):
    start, end = lifetime
    thread = card.get("thread_uuid")
    if not thread:
        raise Unavailable("card thread UUID unavailable")
    for row in reversed(posts):
        when = _parse_instant(row.get("created_at"))
        ident = row.get("id")
        if (row.get("thread_id") == thread and when is not None
                and start <= when <= end and type(ident) is int):
            yield (f"dm:{ident}", f"{_clean(row.get('from_node') or '?', 64)} "
                   f"{_clean(row.get('kind') or '?', 24)} {_clean(row['created_at'], 40)}")


def _memory_results(query):
    # search can embed and rerank just like query (lab ruling #1726 / 102196).
    # shortcut: no verified keyword-only route, use the pinned Phase B route once shipped.
    raise Unavailable("keyword-only not assured on the deployed gbrain (card #1726 phase B)")


def _semantic_entries(card, post_safe):
    query = "\n".join(_clean(card.get(field) or "", 2048) for field in ("title", "body")).strip()
    if not query:
        return
    rows = _memory_results(query)
    rules = _client_rules(post_safe)
    for row in rows:
        if row.get("slug"):
            text = " ".join([row["slug"], *(f"#{tag}" for tag in row.get("tags") or []),
                             *(row.get(field) or "" for field in ("title", "description", "chunk_text"))])
            if _is_client_data(rules, [row["slug"], *parse_okf_links(text)], text):
                yield None
                continue
            yield f"mem:{row['slug']}", _clean(row.get("description") or row.get("title") or "")


def _section(name, as_of, find):
    """``find`` yields (key, description), or None for an entry that is only counted."""
    entries = []
    seen = set()
    merged = withheld = 0
    try:
        for found in find():
            if found is None:
                withheld += 1
                continue
            key, description = found
            key = _clean(key)
            if key in seen:
                merged += 1
                continue
            seen.add(key)
            if len(entries) < ROW_LIMIT:
                entries.append({"key": key, "description": description})
    except Unavailable as exc:
        return {"name": name, "as_of": as_of, "unavailable": _clean(exc), "entries": []}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return {"name": name, "as_of": as_of, "unavailable": "source unreadable or invalid", "entries": []}
    section = {"name": name, "as_of": as_of, "entries": entries,
               "merged_count": merged, "omitted_count": len(seen) - len(entries)}
    if withheld:
        section["withheld_count"] = withheld
    return section


def collect(card, read, thread_url, *, post_safe=False, targets=(), automatic=False):
    now = datetime.now(timezone.utc)
    as_of = now.isoformat(timespec="seconds")
    lifetime = _lifetime(card, now)
    terms = set(_tokens(" ".join([card.get("title") or "", card.get("body") or "", *targets])))

    def dated(find):
        if lifetime is None:
            raise Unavailable("card lifetime unavailable")
        return find()

    try:
        posts = _history(read, thread_url)
        if "body_version" not in card:
            version = 1 + sum(bool(_HEADING.fullmatch(line)) for line in _headings(posts))
        else:
            version = card["body_version"]
            if type(version) is not int or version < 1:
                raise Unavailable("invalid card body version")
        reason = None
    except Unavailable as exc:
        version, reason = None, str(exc)

    def thread_entries():
        if reason:
            raise Unavailable(reason)
        return dated(lambda: _thread_entries(card, lifetime, posts))

    return {"version": version, "version_unavailable": reason, "as_of": as_of, "sections": [
        _section("semantic", as_of, lambda: _semantic_entries(card, post_safe)),
        _section("timeline", as_of, lambda: dated(
            lambda: _timeline_entries(lifetime, terms, relevant_only=automatic, post_safe=post_safe))),
        _board_section(card, read, as_of, post_safe, terms),
        _section("thread", as_of, thread_entries),
    ]}


def redact_json(value):
    if isinstance(value, dict):
        return {redact_json(k): redact_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_json(v) for v in value]
    return redact_text(value, caller="dev-extract") if isinstance(value, str) else value


def render(extract, bibliography):
    version = bibliography["version"]
    header = (f"bibliography v{version}" if version is not None else
              f"bibliography (version unavailable: {bibliography['version_unavailable']})")
    extract = redact_text(_CTRL.sub("", extract), caller="dev-extract") or ""
    # Keep whole redacted lines; leave ample room below both gateway size limits.
    if len(json.dumps(extract).encode("utf-8")) > 96_000:
        out, used = [], 0
        for line in extract.splitlines():
            used += len(json.dumps(line))
            if used > 96_000:
                break
            out.append(line)
        extract = "\n".join(out) + "\ncut: legacy extract exceeded the post budget\n"
    lines = [header, "", extract.rstrip()]
    for section in bibliography["sections"]:
        if section.get("unavailable"):
            lines.append(f"{section['name']} (as of {section['as_of']}): unavailable: {section['unavailable']}")
            continue
        lines += ["", f"## {section['name']} (as of {section['as_of']})"]
        if not section["entries"]:
            lines.append("floor: 0 entries in the available source")
        else:
            for entry in section["entries"]:
                lines.append(f"- {entry['key']} — {entry['description']}")
        if merged := section.get("merged_count"):
            records, keys = ("record", "key") if merged == 1 else ("records", "keys")
            lines.append(f"merged {merged} additional {records} with the same citation {keys}")
        if omitted := section.get("omitted_count"):
            keys = "key" if omitted == 1 else "keys"
            lines.append(f"entry cap: {omitted} additional unique {keys} omitted")
        if count := section.get("withheld_count"):
            if section["name"] == "board":
                noun = "card" if count == 1 else "cards"
                lines.append(f"board: {count} linked {noun} in other projects withheld "
                             "(post visibility is the subject project)")
            else:
                noun = "entry" if count == 1 else "entries"
                lines.append(f"{section['name']}: {count} {noun} with client data withheld")
    return "\n".join(lines) + "\n"
