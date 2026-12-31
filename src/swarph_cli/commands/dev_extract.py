"""``swarph board cards dev-extract`` — a small pinned "dev extract" for spec/plan
cards (card #1410, #559 phase 2; re-spec of #1396).

The extract JOINS two halves, each with its own as-of pin:

* Codegraph half (READ-ONLY index.db): symbols with file:line, caller
  counts, routes + params; per repo the ``indexed_origin_main`` sha
  (#1393) plus ``repos.indexed_at``. No covering-tests section.
* Federation half (READ-ONLY federation-report.txt + structurizr workspace):
  the report header stamp plus ``Layer N:`` lines only, and deploy units
  for visible repos — no rels/depends-on/blast-radius/arrow/import lines.
  STALE when older than the last repo.merged for a repo.
  A local ref is not evidence when it cannot be trusted (card #1436):
  ``git fetch origin main`` fails, origin is not the index slug, or the
  branch tracks a remote other than that slug. Slug compare is
  case-insensitive. A missing FETCH_HEAD is not itself stale — the fetch
  runs, including under ``--print-only``, and writes FETCH_HEAD and
  ``refs/remotes/origin/main`` only (15s, one repo at a time). Other
  ``refs/remotes/origin/*`` refs do not move. A recorded fetch older than
  ``FETCH_TRUST_BOUND_HOURS`` is not evidence. FETCH_HEAD is
  ``git rev-parse FETCH_HEAD``; unreadable FETCH_HEAD, or a commit that
  is not the ref commit, is not evidence. ``fresh`` requires that same
  commit on the compared ref, and a report stamp for it. The line names
  the commit the report described and the ref compared. Printed origin
  URLs drop every userinfo form (user-only, ``user:password``, scp
  ``user@host:path``) and carry no query or fragment. Fetch errors are
  redacted before the 180-character cut. A malformed origin URL reads
  not fresh and does not abort the other repos. swarph-cli defines no
  canonical-remote map; the codegraph index
  ``repos.slug`` is the identity already stored, and an empty slug says
  the canonical remote is not defined.

Posting uses the board path when ``--card`` is given WITHOUT
``--print-only``; otherwise prints and posts nothing. Nothing is deployed.

Zeros print as FLOORs, unreadable sources as ``unavailable: <reason>``.

Privacy (#1410): public repos are always visible; the card project's
``card-allowlist.json`` repos join them ONLY when ``entitled`` is True —
the runner's OWN direct ``execute`` grant (``GET /peers/{peer}/grants``,
exact-grantee direct row). Default False is public only (fail closed);
print mode names withheld repos, post-safe mode is count-only — posted
bodies carry full public rows and only locations for the private repos that
``card-post-allowlist.json`` names for the project. No withheld or missing repo names in the index output.
A posted row never depends on whether a hidden repo has the name in question.
So the file names of a repo on that list are shown as they are: do not list a
repo whose file names must stay unseen, or that holds a copy of a foreign one.

Known limit, STATED not solved (#20/#1369): same-box cells share a uid
and can open index.db directly, so this gate binds the CLI's composed view
(print vs post-safe), not the file. Every row-returning SQL statement
carries an explicit LIMIT (pinned by ``test_every_row_query_is_bounded``);
caller counts are ``COUNT(*)`` aggregates; the renderer enforces
``--max-lines`` and states what was cut.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import time

DEFAULT_INDEX = os.path.expanduser("~/.swarph/codegraph/index.db")
DEFAULT_FED_REPORT = os.path.expanduser("~/.swarph/codegraph/federation-report.txt")
DEFAULT_STRUCTURIZR_WS = os.path.expanduser(
    "~/.swarph/codegraph/structurizr/workspace.json"
)
DEFAULT_FED_DOCS_DB = os.path.expanduser("~/.swarph/federation/outputs/fed-docs.db")
DEFAULT_CARD_ALLOWLIST = os.path.expanduser(
    "~/.swarph/codegraph/card-allowlist.json"
)
# A post is read by everybody who may read the card, so it has a list of its own:
# a repository on the screen list is not thereby shown in posts.
DEFAULT_POST_ALLOWLIST = os.path.expanduser(
    "~/.swarph/codegraph/card-post-allowlist.json"
)

MAX_AUTO_TOKENS = 8
ROW_LIMIT = 8
FED_REPORT_LINE_CAP = 300
DEFAULT_MAX_LINES = 60

FLOOR_CALLERS = "0 callers (floor: HTTP callers not linked yet)"
FLOOR_ROUTES = "0 routes (floor: route registry not linked for this symbol)"

# swarph-cli does not define a canonical git remote or a fetch-age bound.
# ``repos.slug`` in the codegraph index (owner/repo) is the identity that
# index already stores. A remote URL is that remote when its owner/repo
# matches the slug. A recorded fetch older than this many hours is not
# evidence the local ref is current (card #1436).
FETCH_TRUST_BOUND_HOURS = 24
COMPARED_REF = "refs/remotes/origin/main"
_REPO_STAMP_RE = re.compile(r"^# repo (\S+) ([0-9a-f]{7,40}) (\S+)\s*$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

_TOKEN_RE = re.compile(r"`([^`]+)`")
_SNAKE_RE = re.compile(r"(?<![A-Za-z0-9_])_?[a-z][a-z0-9]*(?:_[a-z0-9]+){1,}")
_ROUTE_RE = re.compile(r"(?:POST|GET|PUT|PATCH|DELETE)\s+/\S+|/\S*chat\S*|/\S*sync\S*")

# Junk-target stoplist (#788: `?`/`none` can never be symbols).
_JUNK_WORDS = frozenset({"none", "null", "nil", "n/a", "na", "undefined"})
_ROUTE_TOKEN_RE = re.compile(r"(?:POST|GET|PUT|PATCH|DELETE)\s+/\S+")
_SHELL_META_RE = re.compile(r"[=|><;$&*`(){}\[\]\"']")


def is_lookup_token(tok: str) -> bool:
    """True when `tok` is worth an index lookup; else junk (#792/#788)."""
    t = (tok or "").strip()
    if len(t) < 2:
        return False
    if t.lower() in _JUNK_WORDS:
        return False
    if _ROUTE_TOKEN_RE.fullmatch(t):
        return True
    if re.search(r"\s", t):
        return False
    if _SHELL_META_RE.search(t):
        return False
    return True


def _normalize_token(tok: str) -> str:
    """Call-site / def-site spelling → bare symbol name (pure, #1410)."""
    t = (tok or "").strip()
    m = re.match(r"(?i)^\s*def\s+(.+?)\s*$", t)
    if m:
        t = m.group(1).strip()
    m2 = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\(.*\)$", t)
    if m2:
        t = m2.group(1)
    return t


def extract_card_tokens(card: dict, cap: int = MAX_AUTO_TOKENS) -> list:
    """Candidate symbol tokens from a card's title+body (bounded, pure)."""
    text = f"{(card or {}).get('title') or ''}\n{(card or {}).get('body') or ''}"
    seen: list = []

    def _add(tok: str):
        tok = _normalize_token(tok).strip().strip("\"'.,;:()[]")
        if tok and tok not in seen and len(tok) <= 80 and is_lookup_token(tok):
            seen.append(tok)

    for m in _TOKEN_RE.finditer(text):
        _add(m.group(1))
    for m in _SNAKE_RE.finditer(text):
        _add(m.group(0))
    for m in _ROUTE_RE.finditer(text):
        _add(m.group(0))
    return seen[:cap]


def open_ro_index(index_path: str, timeout_ms: int = 2000):
    """Open the codegraph index STRICTLY read-only (mode=ro never writes)."""
    con = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True, timeout=1.0)
    con.execute(f"PRAGMA busy_timeout={int(timeout_ms)}")
    return con


REQUIRED_INDEX_TABLES = ("repos", "symbols")


def probe_index(con) -> str | None:
    """Health probe: None when the index is usable, else a reason."""
    try:
        have = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' LIMIT 50"
        ).fetchall()}
    except sqlite3.Error as exc:
        return f"unreadable index ({exc})"
    missing = [t for t in REQUIRED_INDEX_TABLES if t not in have]
    if missing:
        return f"index missing required tables: {', '.join(missing)}"
    # Every column the row queries use (a dropped one would swallow into []
    # and print an honest-looking floor for a broken source).
    try:
        con.execute("SELECT name, visibility, indexed_at, path FROM repos LIMIT 1").fetchall()
        con.execute("SELECT id, repo, name, kind, file_path, start_line,"
                    " qualified_name, signature FROM symbols LIMIT 1").fetchall()
        con.execute("SELECT src_symbol, dst_symbol, edge_type FROM edges LIMIT 1").fetchall()
    except sqlite3.Error as exc:
        return f"unreadable index ({exc})"
    # Tables present but zero rows is not a pinnable index.
    try:
        n_repos = con.execute("SELECT COUNT(*) FROM repos").fetchone()[0]
        n_syms = con.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
    except sqlite3.Error as exc:
        return f"unreadable index ({exc})"
    if not n_repos or not n_syms:
        return (f"empty index: repos has {n_repos} rows, symbols has"
                f" {n_syms} rows (nothing pinned yet)")
    return None


def repo_registry(con) -> dict:
    """{repo: {visibility, indexed_at, path}} — one bounded row query.

    A repo that is missing here is not hidden from posts, so a list that may
    be cut short counts as no list: nothing is visible then.
    """
    out = {}
    try:
        rows = con.execute(
            "SELECT name, visibility, indexed_at FROM repos LIMIT 5001"
        ).fetchall()
    except sqlite3.Error:
        return {}
    if len(rows) > 5000:
        return {}
    for name, vis, indexed_at in rows:
        out[name] = {"visibility": vis, "indexed_at": indexed_at}
    try:
        paths = dict(con.execute("SELECT name, path FROM repos LIMIT 5001").fetchall())
    except sqlite3.Error:
        paths = {}
    for name, p in paths.items():
        if name in out:
            out[name]["path"] = p
    try:
        slugs = dict(con.execute(
            "SELECT name, slug FROM repos LIMIT 5001").fetchall())
    except sqlite3.Error:
        slugs = {}
    for name, slug in slugs.items():
        if name in out and isinstance(slug, str):
            out[name]["slug"] = slug
    return out


def load_card_allowlist(path: str | None = DEFAULT_CARD_ALLOWLIST) -> dict:
    """Card allowlist (`{project_slug: [repo]}`); fail closed to `{}`."""
    if not path:
        return {}
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key.strip(): sorted(
                {str(r).strip() for r in val
                 if isinstance(r, str) and str(r).strip()})
            for key, val in data.items()
            if isinstance(key, str) and key.strip() and isinstance(val, list)}


def card_project_slug(card: dict | None, projects: list | None = None) -> str | None:
    """The card's board project slug via ``project_id`` → projects rows."""
    if not isinstance(card, dict):
        return None
    for key in ("project", "project_slug", "slug"):
        val = card.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    pid = card.get("project_id")
    if pid is None or not projects:
        return None
    for proj in projects:
        if (isinstance(proj, dict)
                and (proj.get("id") == pid or str(proj.get("id")) == str(pid))):
            slug = proj.get("slug")
            if isinstance(slug, str) and slug.strip():
                return slug.strip()
    return None


def posted_project_slug(card: dict, projects: list) -> str | None:
    """Bind the audience to the same project ID used by the guarded POST."""
    pid = card.get("project_id")
    if type(pid) is not int or not isinstance(projects, list):
        return None
    matches = [r for r in projects if isinstance(r, dict) and str(r.get("id")) == str(pid)]
    if len(matches) != 1:
        return None
    slug = matches[0].get("slug")
    if not isinstance(slug, str) or not slug.strip():
        return None
    slug = slug.strip()
    for key in ("project", "project_slug", "slug"):
        if card.get(key) is not None and card[key] != slug:
            return None
    return slug


# Whole `swarph-...` tokens in card prose are repo references; anything
# else hyphenated (prose, peer names) is never a repo claim.
_SWARPH_REPO_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(swarph-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)"
    r"(?![A-Za-z0-9_.-])", re.IGNORECASE)


def card_named_missing_repos(card: dict | None, registry: dict) -> list:
    """Card-named `swarph-...` repos absent from the registry (pure)."""
    if not isinstance(card, dict) or not registry:
        return []
    text = f"{card.get('title') or ''}\n{card.get('body') or ''}"
    lowered = {str(r).lower() for r in registry}
    seen = {m.group(1) for m in _SWARPH_REPO_RE.finditer(text)}
    return sorted(n for n in seen if n.lower() not in lowered)


def split_visible(registry: dict, project_slug: str | None = None,
                  card_allowlist: dict | None = None,
                  entitled: bool = False) -> tuple:
    """Public repos + the card project's allowlisted repos are visible."""
    entries = (card_allowlist.get(project_slug)
               if entitled and isinstance(card_allowlist, dict) and project_slug else None)
    allowed = {r for r in entries if isinstance(r, str) and r} if isinstance(entries, list) else set()
    visible = sorted(n for n, m in registry.items()
                     if m.get("visibility") == "public" or n in allowed)
    withheld = sorted(n for n in registry if n not in visible)
    return visible, withheld


def find_symbols(con, token: str, visible: list, limit: int = ROW_LIMIT) -> list:
    """Exact-name symbol rows in visible repos (`import` rows excluded)."""
    if not visible:
        return []
    qmarks = ",".join("?" * len(visible))
    try:
        rows = con.execute(
            "SELECT id, repo, name, kind, file_path, start_line, qualified_name,"
            " signature FROM symbols WHERE name = ? AND kind NOT IN ('import', 'file')"
            f" AND repo IN ({qmarks}) LIMIT ?",
            [token, *visible, limit],
        ).fetchall()
    except sqlite3.Error:
        return []
    return [{"id": sid, "repo": repo, "name": name, "kind": kind, "file_path": fp,
             "start_line": ln, "qualified_name": qual or "", "signature": sig or ""}
            for sid, repo, name, kind, fp, ln, qual, sig in rows]


def _is_test_path(file_path: str) -> bool:
    """True when `file_path` lives under a tests/ dir."""
    fp = (file_path or "").replace("\\", "/")
    return fp == "tests" or fp.startswith("tests/") or "/tests/" in fp


def withheld_symbol_repos(con, token: str, withheld: list,
                          limit: int = ROW_LIMIT) -> dict:
    """Exact-name symbol match in WITHHELD repos — repo names only."""
    if not withheld or not token:
        return {}
    qmarks = ",".join("?" * len(withheld))
    try:
        rows = con.execute(
            "SELECT DISTINCT repo, file_path FROM symbols WHERE name = ?"
            " AND kind != 'import'"
            f" AND repo IN ({qmarks}) LIMIT ?",
            [token, *withheld, limit],
        ).fetchall()
    except sqlite3.Error:
        return {}
    by_repo: dict = {}
    for repo, fp in rows:
        by_repo.setdefault(repo, []).append(fp or "")
    return {repo: (bool(fps) and all(_is_test_path(f) for f in fps))
            for repo, fps in sorted(by_repo.items())}


def _escape_like(s: str) -> str:
    """Escape LIKE metacharacters so `--path %` matches a literal `%`."""
    return (s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))


def find_symbols_by_path(con, path_arg: str, visible: list,
                         limit: int = ROW_LIMIT) -> list:
    """Symbols whose file_path matches `path` or `path:line`."""
    if not visible or not path_arg:
        return []
    path, _, line = (path_arg or "").rpartition(":")
    if not path or not line.isdigit():
        path, line = path_arg, None
    qmarks = ",".join("?" * len(visible))
    like = "%/" + _escape_like(path.lstrip("/"))
    extra = " AND start_line = ?" if line is not None else ""
    args = ([path, like, *visible]
            + ([int(line)] if line is not None else []) + [limit])
    try:
        rows = con.execute(
            "SELECT id, repo, name, kind, file_path, start_line, qualified_name,"
            " signature FROM symbols WHERE (file_path = ? OR file_path LIKE ? ESCAPE '\\')"
            " AND kind != 'import'"
            f" AND repo IN ({qmarks}){extra} LIMIT ?",
            args,
        ).fetchall()
    except sqlite3.Error:
        return []
    return [{"id": sid, "repo": repo, "name": name, "kind": kind, "file_path": fp,
             "start_line": ln, "qualified_name": qual or "", "signature": sig or ""}
            for sid, repo, name, kind, fp, ln, qual, sig in rows]


def find_files(con, token: str, visible: list, limit: int = ROW_LIMIT) -> list:
    """One location per visible file. Prefer its file row over a definition."""
    if not visible or not token or "/" in token or "\\" in token:
        return []

    def matches(path):
        base = (path or "").replace("\\", "/").rsplit("/", 1)[-1]
        return token == base or token == os.path.splitext(base)[0]

    marks = ",".join("?" * len(visible))
    # LIKE only narrows the scan. Match the literal basename or stem before
    # ranking, so prefixes, wildcard characters and repeated rows cost no slots.
    try:
        con.create_function("matches_filename", 1, matches)
        rows = con.execute(
            "SELECT id, repo, name, kind, file_path, start_line, qualified_name, signature FROM ("
            " SELECT id, repo, name, kind, file_path, start_line, qualified_name, signature,"
            " ROW_NUMBER() OVER (PARTITION BY repo, file_path"
            " ORDER BY (kind='file') DESC, start_line, id) AS pos"
            f" FROM symbols WHERE repo IN ({marks}) AND kind != 'import'"
            " AND file_path LIKE ? ESCAPE '\\' AND matches_filename(file_path)"
            ") WHERE pos=1 ORDER BY repo, file_path LIMIT ?",
            [*visible, "%" + _escape_like(token) + "%", limit],
        ).fetchall()
    except sqlite3.Error:
        return []
    return [{"id": sid, "repo": repo, "name": name, "kind": kind, "file_path": fp,
             "start_line": ln, "qualified_name": qual or "", "signature": sig or ""}
            for sid, repo, name, kind, fp, ln, qual, sig in rows]


def _path_withholds(file_path: str | None, withheld) -> bool:
    """True when a WITHHELD repo name appears as a path component."""
    if not file_path or not withheld:
        return False
    comps = [p for p in re.split(r"[\\/]+", file_path) if p]
    for repo in withheld or []:
        want = _name_parts(repo)
        if not want:
            continue
        for comp in comps:
            if _name_parts(comp) == want:
                return True
    return False


def find_routes(con, token: str, visible: list, limit: int = ROW_LIMIT) -> list:
    """Route-kind rows matching the route's own `name` (never qualified)."""
    if not visible:
        return []
    tok = (token or "").rstrip("/")
    if len(tok) < 2:
        return []
    qmarks = ",".join("?" * len(visible))
    like = f"%{tok}%"
    try:
        rows = con.execute(
            "SELECT id, repo, name, file_path, start_line, signature FROM symbols"
            " WHERE kind = 'route' AND name LIKE ?"
            f" AND repo IN ({qmarks}) LIMIT ?",
            [like, *visible, limit],
        ).fetchall()
    except sqlite3.Error:
        return []
    return [
        {"id": sid, "repo": r, "name": n, "file_path": fp, "start_line": ln, "signature": s or ""}
        for sid, r, n, fp, ln, s in rows
    ]


def caller_count(con, symbol_id: int, visible: list) -> int | None:
    """COUNT(*) of 'calls' edges from visible repos (aggregate, no rows)."""
    if not visible:
        return 0
    qmarks = ",".join("?" * len(visible))
    try:
        return con.execute(
            "SELECT COUNT(*) FROM edges e JOIN symbols src ON src.id = e.src_symbol"
            f" WHERE e.dst_symbol = ? AND e.edge_type = 'calls'"
            f" AND src.repo IN ({qmarks})",
            (symbol_id, *visible),
        ).fetchone()[0]
    except sqlite3.Error:
        return None


def _name_parts(s: str) -> list:
    """A name split on every separator layer (feeds `_path_withholds`)."""
    return [p for p in re.split(r"[-_./]+", (s or "").lower()) if p]


# Federation report lines are kept by LINE SHAPE: only `Layer N:` headers.
_LAYER_RE = re.compile(r"^\s*Layer \d+:\s*$")


def read_fed_report(path: str,
                    line_cap: int = FED_REPORT_LINE_CAP) -> dict:
    """Header stamp + `Layer N:` lines of the federation report (capped)."""
    lines: list = []
    try:
        # encoding pinned: the report carries glyphs cp1252 cannot round-trip.
        with open(path, encoding="utf-8", errors="replace") as fh:
            for _ in range(line_cap + 1):
                try:
                    lines.append(next(fh))
                except StopIteration:
                    break
    except OSError as exc:
        return {"status": f"unavailable: {exc.strerror or exc}"}
    cut = len(lines) > line_cap
    lines = lines[:line_cap]
    generated = next(
        (ln for ln in lines[:5] if ln.startswith("# generated")), ""
    ).strip("# \n")
    if not generated:
        return {"status": "unavailable: no header stamp"}
    layers = [ln.strip() for ln in lines if _LAYER_RE.match(ln)]
    repo_commits = {}
    for ln in lines:
        m = _REPO_STAMP_RE.match(ln.strip())
        if m:
            repo_commits[m.group(1)] = m.group(2)
    return {
        "status": "ok", "generated": generated,
        "layers": layers, "cut": cut, "scanned": min(len(lines), line_cap),
        "repo_commits": repo_commits,
    }


def _stamp_time(generated: str) -> str | None:
    """First timestamp token of the header stamp (None when unparseable)."""
    text = (generated or "").strip()
    if text[:9].lower() == "generated":
        text = text[9:].strip()
    tok = (text.split() or [""])[0]
    return tok if _parse_instant(tok) is not None else None


def read_structurizr(path: str, repos: list) -> dict:
    """Deploy units for `repos` (container `group` per matched repo)."""
    try:
        with open(path, encoding="utf-8") as fh:
            ws = json.load(fh)
    except (OSError, ValueError) as exc:
        return {"status": f"unavailable: {getattr(exc, 'strerror', None) or exc}"}
    model = ws.get("model", {}) if isinstance(ws, dict) else {}
    by_name = {}
    for s in model.get("softwareSystems", []) or []:
        for c in (s.get("containers", []) or []) if isinstance(s, dict) else []:
            if isinstance(c, dict):
                by_name[str(c.get("name", "")).lower()] = c
    matched, deploy = [], []
    for repo in repos:
        c = by_name.get(repo.lower())
        if not isinstance(c, dict):
            continue
        matched.append(repo)
        group = c.get("group")
        if group and str(group) not in deploy:
            deploy.append(str(group))
    return {
        "status": "ok",
        "matched": matched[:ROW_LIMIT],
        "deploy_units": deploy[:ROW_LIMIT],
    }


def _one_line(text: str, limit: int = 180) -> str:
    line = " ".join((text or "").split())
    return line[:limit]


def owner_repo(url: str) -> str | None:
    """``owner/repo`` from a git remote URL, or None when it has no such pair."""
    raw = (url or "").strip().rstrip("/")
    if raw.endswith(".git"):
        raw = raw[:-4]
    if raw.startswith("file://"):
        from urllib.parse import unquote
        raw = unquote(raw[7:])
    elif "://" in raw:
        raw = raw.split("://", 1)[1]
        host = raw.split("/", 1)[0]
        if "@" in host:
            raw = raw.split("@", 1)[1]
    elif re.match(r"^[A-Za-z]:", raw):
        pass  # Windows path — drive letter is not scp-style host:path
    elif ":" in raw:
        raw = raw.split(":", 1)[1]
    parts = [p for p in re.split(r"[/\\]+", raw) if p]
    if len(parts) < 2:
        return None
    return f"{parts[-2]}/{parts[-1]}"


def _same_slug(owner: str | None, slug: str) -> bool:
    """Index slug vs remote owner/repo. Case-insensitive (PROVEN vs proven)."""
    return owner is not None and owner.casefold() == slug.casefold()


_URL_USERINFO_RE = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?:[^/\s@]+)(?::[^/\s@]*)?@",
    re.IGNORECASE,
)
# Query or fragment on a scheme URL inside a git error line.
_PRINTED_QUERY_RE = re.compile("(://[^\\s'\"]*?)[?#][^\\s'\"]*")
# ``user@host:`` as ssh prints it (``user@host: Permission denied``).
_SCP_USER_RE = re.compile("(?<![\\w./-])[^\\s/:@'\"]+@(?=[^\\s/:@'\"]+:)")


def _strip_scp_user(url: str) -> str:
    """``user@host:path`` → ``host:path``. A Windows drive is not scp."""
    if re.match(r"^[A-Za-z]:", url):
        return url
    if "@" not in url:
        return url
    _user, rest = url.split("@", 1)
    if ":" not in rest or not rest.split(":", 1)[0]:
        return url
    return rest


def _strip_userinfo_parsed(url: str) -> str:
    """Strip userinfo, query, and fragment. Raises ValueError on a bad URL."""
    from urllib.parse import urlsplit, urlunsplit
    if "://" not in url:
        return re.split(r"[?#]", _strip_scp_user(url))[0]
    parts = urlsplit(url)
    # ``.port`` / ``.hostname`` raise ValueError for ``:notaport`` and ``[bad``.
    if parts.username is None and parts.password is None:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _strip_userinfo(url: str) -> str:
    """Drop userinfo before an origin URL is printed.

    Covers user-only (``https://TOKEN@host``, ``ssh://TOKEN@host``),
    ``user:password``, and scp-style ``TOKEN@host:path``. A printed origin
    keeps neither a query nor a fragment. A malformed URL (``ValueError``
    from urllib) is redacted and does not propagate.
    """
    try:
        return _strip_userinfo_parsed(url)
    except ValueError:
        return re.split(
            r"[?#]", _URL_USERINFO_RE.sub(r"\g<scheme>", url or ""))[0]


def _redact_printed(text: str) -> str:
    """Drop userinfo and any query or fragment embedded in a git error line.

    Scheme URLs lose userinfo, then query and fragment. An scp denial
    (``user@host: Permission denied``) loses the user too.
    """
    if not text:
        return text
    text = _PRINTED_QUERY_RE.sub(r"\1", _URL_USERINFO_RE.sub(r"\g<scheme>", text))
    return _SCP_USER_RE.sub("", text)


def _same_commit(report_sha, ref_sha) -> bool:
    """True only when both shas name one commit (full or unique prefix)."""
    if not isinstance(report_sha, str) or not isinstance(ref_sha, str):
        return False
    a, b = report_sha.strip().lower(), ref_sha.strip().lower()
    if not _SHA_RE.fullmatch(a) or not _SHA_RE.fullmatch(b):
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return long_.startswith(short)


def _git(repo: str, args: list, timeout: int = 10):
    """One git invocation. None on timeout or if git cannot be started."""
    try:
        return subprocess.run(
            ["git", "-C", repo, "-c", "core.hooksPath=/dev/null", *args],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git_out(repo: str, args: list, timeout: int = 10) -> str | None:
    proc = _git(repo, args, timeout=timeout)
    if proc is None or proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip()
    return text or None


def _ref_snapshot(repo_path: str) -> dict:
    """Local ``refs/remotes/origin/main`` sha and committer time, if present."""
    sha = _git_out(repo_path, ["rev-parse", "--verify", COMPARED_REF])
    if not sha or not _SHA_RE.fullmatch(sha):
        sha = None
    merged = _git_out(repo_path, ["log", "-1", "--format=%cI", COMPARED_REF])
    return {"sha": sha, "merged_at": merged}


def _remote_untrusted(repo_path: str, canonical_slug: str | None) -> str | None:
    """Origin or the upstream's remote is not the canonical slug.

    The upstream check reads that remote's URL and compares owner/repo.
    It does not match the literal ``fork/main``. ``upstream/main`` and
    ``fork/dev`` are not fresh when those remotes are not canonical.
    """
    slug = (canonical_slug or "").strip()
    if not slug:
        return ("canonical remote is not defined "
                "(swarph-cli has no canonical-remote map; index slug is empty)")
    url = _git_out(repo_path, ["remote", "get-url", "origin"])
    if not url:
        return (f"origin is not the canonical remote {slug} "
                "(origin URL unreadable)")
    if not _same_slug(owner_repo(url), slug):
        return f"origin {_strip_userinfo(url)} is not the canonical remote {slug}"
    upstream = _git_out(
        repo_path, ["rev-parse", "--abbrev-ref", "@{upstream}"])
    if not upstream:
        return None
    short = upstream[len("refs/remotes/"):] if upstream.startswith(
        "refs/remotes/") else upstream
    remote_name = short.split("/", 1)[0]
    remote_url = (_git_out(repo_path, ["remote", "get-url", remote_name])
                  if remote_name else None)
    if not remote_url or not _same_slug(owner_repo(remote_url), slug):
        return f"branch tracks {short}"
    return None


def _fetch_age_untrusted(repo_path: str, now: float) -> str | None:
    """Recorded fetch older than ``FETCH_TRUST_BOUND_HOURS``.

    A missing FETCH_HEAD is not stale. A fresh clone or worktree falls
    through so the fetch below can record one.
    """
    bound = f"{FETCH_TRUST_BOUND_HOURS}h"
    rel = _git_out(repo_path, ["rev-parse", "--git-path", "FETCH_HEAD"])
    path = None
    if rel:
        path = rel if os.path.isabs(rel) else os.path.join(repo_path, rel)
    if not path or not os.path.isfile(path):
        return None
    mtime = os.path.getmtime(path)
    if now - mtime > FETCH_TRUST_BOUND_HOURS * 3600:
        import datetime as _dt
        stamp = _dt.datetime.fromtimestamp(
            mtime, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"last fetch {stamp} is older than {bound}"
    return None


def _fetch_untrusted(repo_path: str) -> str | None:
    """``git fetch origin main`` failed, so a remote merge is invisible.

    The refspec is ``origin main``, as merge_watch fetches it, so an
    unrelated branch conflict does not fail a healthy main. This writes
    FETCH_HEAD and the origin main ref in the checkout, including under
    ``--print-only``. One repo at a time, 15s.
    """
    proc = _git(repo_path, ["fetch", "--quiet", "--no-tags", "origin", "main"],
                timeout=15)
    if proc is not None and proc.returncode == 0:
        return None
    if proc is None:
        detail = "git fetch origin main failed"
    else:
        raw = proc.stderr or proc.stdout or ""
        detail = _one_line(_redact_printed(raw)) or "git fetch origin main failed"
    return f"fetch failed: {detail}"


def _fetch_head_sha(repo_path: str) -> str | None:
    """Sha from ``git rev-parse FETCH_HEAD``, or None when that fails."""
    sha = (_git_out(repo_path, ["rev-parse", "FETCH_HEAD"]) or "").lower()
    if not _SHA_RE.fullmatch(sha):
        return None
    return sha


def read_ref_trust(repo_path: str | None,
                   canonical_slug: str | None = None,
                   *, now: float | None = None) -> dict:
    """Whether local origin/main may be compared to the federation build.

    Untrusted results still name the local ref. A trusted result is a
    canonical origin whose upstream remote is that same owner/repo,
    fetched inside the bound, whose ``git fetch origin main`` succeeded
    just now and whose FETCH_HEAD names that same ref. The ref is read
    again after the fetch, including when the fetch fails.
    """
    moment = time.time() if now is None else now
    base = {
        "ref": COMPARED_REF, "ref_sha": None, "merged_at": None,
        "trusted": False, "reason": None, "report_sha": None,
    }
    if not repo_path or not os.path.isdir(repo_path):
        base["reason"] = "repo path is not a directory"
        return base
    snap = _ref_snapshot(repo_path)
    base["ref_sha"] = snap["sha"]
    base["merged_at"] = snap["merged_at"]
    # Remote check (card #1436): origin, or the upstream's remote, is not canonical.
    remote_reason = _remote_untrusted(repo_path, canonical_slug)
    if remote_reason:
        base["reason"] = remote_reason
        return base
    # Age check (card #1436): a recorded fetch older than the bound.
    # Missing FETCH_HEAD falls through to the fetch.
    age_reason = _fetch_age_untrusted(repo_path, moment)
    if age_reason:
        base["reason"] = age_reason
        return base
    # Fetch ``origin main``. Re-read the ref after the attempt, success or
    # failure, so the compared sha is not the pre-fetch commit.
    fetch_reason = _fetch_untrusted(repo_path)
    snap = _ref_snapshot(repo_path)
    base["ref_sha"] = snap["sha"]
    base["merged_at"] = snap["merged_at"]
    if fetch_reason:
        base["reason"] = fetch_reason
        return base
    # A good fetch can still leave origin/main behind: no refspec, or a
    # narrow one, writes FETCH_HEAD and does not move the ref. Those
    # commits differ, so the ref is not fresh. Unreadable FETCH_HEAD is
    # not fresh either — do not skip the compare.
    fetched = _fetch_head_sha(repo_path)
    if not fetched:
        base["reason"] = "FETCH_HEAD unreadable after fetch"
        return base
    if snap["sha"] and not _same_commit(fetched, snap["sha"]):
        base["reason"] = "fetched commit differs from the ref commit"
        return base
    if not snap["merged_at"]:
        base["reason"] = "origin/main has no commit time after fetch"
        return base
    base["trusted"] = True
    base["reason"] = None
    return base


def indexed_sha(repo_path: str | None) -> str | None:
    """Pinned sha from the repo's .codegraph/indexed_origin_main (#1393)."""
    if not repo_path:
        return None
    try:
        with open(os.path.join(repo_path, ".codegraph", "indexed_origin_main"),
                  encoding="utf-8") as fh:
            sha = fh.read().strip().split()[0]
        return sha if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha) else None
    except (OSError, IndexError):
        return None


WITHHOLD_REASON = ("not public and not listed for this card's project in card-allowlist.json; "
                   "card artifacts show public repos plus the card project allowlist only")


POST_SAFE_WITHHOLD_TAIL = "names not shown in posted extracts"


_LOCATION_FIELDS = ("repo", "file_path", "start_line", "name", "kind", "callers")


def _private_location(row, route):
    """Project by inclusion. Reject malformed locations rather than printing raw fields."""
    loc = {key: row.get(key) for key in _LOCATION_FIELDS}
    if route:
        loc["kind"] = "route"
    path, name, kind = loc["file_path"], loc["name"], loc["kind"]
    if (not all(isinstance(s, str) and s and s.isprintable()
                for s in (loc["repo"], path, name, kind))
            or type(loc["start_line"]) is not int or loc["start_line"] < 0
            or (loc["callers"] is not None and type(loc["callers"]) is not int)
            or re.match(r"^(?:[\\/]|[A-Za-z]:)", path)
            or ".." in re.split(r"[\\/]", path)
            or not re.fullmatch(r"[\w-]+", kind)):
        return None
    if kind == "route":
        if not re.fullmatch(r"(?:[A-Z]+ )?/[\w./{}:~-]*", name):
            return None
    elif kind == "file":
        loc["name"] = re.split(r"[\\/]", path)[-1]
    elif not re.fullmatch(r"[\w.$-]+", name):
        return None
    return loc


def _posted_extract(ex):
    """Shared text and JSON policy. Prose sources have their own visibility rules."""
    registry = ex.get("registry", {})
    hidden = set(ex.get("withheld", ()))
    public = {n for n, meta in registry.items() if meta.get("visibility") == "public"}
    private = set()
    if ex.get("entitled") is True and ex.get("project_slug"):
        private = set(ex.get("visible", ())).intersection(registry) - public - hidden

    # A record about the box may itself name a withheld repo, for instance a
    # deploy group. Check structured values only; rows are judged by their repo.
    pattern = (re.compile(r"(?<![^\W_])(?:" + "|".join(map(re.escape, hidden))
                          + r")(?![^\W_])", re.I) if hidden else None)

    def safe(value):
        if isinstance(value, dict):
            return all(safe(v) for v in value.values())
        if isinstance(value, list):
            return all(safe(v) for v in value)
        return not (pattern and isinstance(value, str) and pattern.search(value))

    out = dict(ex, withheld_count=len(hidden), withheld_hits={}, missing_repos=[])
    out["visible"] = [r for r in ex.get("visible", []) if r in public and safe(r)]
    if not safe(ex.get("project_slug")):
        out["project_slug"] = None
    out["registry"] = {r: {k: v for k, v in meta.items() if k != "path" and safe(v)}
                       for r, meta in registry.items() if r in public and safe(r)}
    out["pins"] = {r: pin for r, pin in ex.get("pins", {}).items()
                   if r in public and safe(r) and safe(pin)}
    for key in ("index", "federation_report"):
        if key in ex:
            out[key] = {k: v for k, v in ex[key].items() if k != "path" and safe(v)}
    if "structurizr" in ex:
        st = ex["structurizr"]
        matched = st.get("matched", [])
        # A local extract can combine deployment groups without attribution.
        # The posting path asks for public groups only in the first place.
        units = st.get("deploy_units", []) if set(matched) <= public else []
        out["structurizr"] = dict(st, matched=[r for r in matched if r in public and safe(r)],
                                  deploy_units=[u for u in units if safe(u)])

    for section in ("symbols", "routes"):
        rows = []
        for row in ex.get(section, []):
            repo = row["repo"]
            if repo in private:
                row = _private_location(row, section == "routes")
            elif repo not in public:
                continue
            # No look at hidden names here: a row that vanishes only when a
            # repo of that name exists tells that it exists. A public row is
            # public; the post list says whose file names may be seen.
            if row:
                rows.append(row)
        out[section] = rows
    # Echo the card's own words, found or not: its readers have them already.
    # Of what the runner typed, echo only what resolved: suppressing a guessed
    # repo name only when it exists would tell a hidden repository from a miss.
    own = set(out.pop("card_tokens", ()))
    hits = out["symbols"] + out["routes"]
    out["repos_hit"] = sorted({row["repo"] for row in hits})
    names = {row["name"] for row in hits}
    paths = set()
    for row in hits:
        path = row.get("file_path") or ""
        base = path.replace("\\", "/").rsplit("/", 1)[-1]
        names.update((base, os.path.splitext(base)[0]))
        paths.update((path, f"{path}:{row['start_line']}"))
    out["tokens"] = [v for v in ex.get("tokens", []) if v in own or v in names]
    out["paths"] = [v for v in ex.get("paths", [])
                    if any(p == v or p.endswith("/" + v) for p in paths)]
    return out


def redact_for_json(ex: dict, post_safe: bool = False) -> dict:
    """A `--json`-safe copy of the extract (never mutates the input)."""
    out = dict(ex)
    withheld = set(ex.get("withheld") or [])
    if post_safe:
        return dict(_posted_extract(ex), withheld=[])
    if "routes" in ex:
        out["routes"] = [{k: v for k, v in r.items() if k != "callers"} for r in ex["routes"]]
    out["registry"] = {
        n: ({"name": n, "visibility": (m or {}).get("visibility"),
             "reason": WITHHOLD_REASON} if n in withheld else m)
        for n, m in (ex.get("registry") or {}).items()
    }
    return out


def fed_docs_state(fed_docs_db: str) -> str:
    """fed-docs.db presence wording; no path, since the text is posted on cards."""
    if not os.path.exists(fed_docs_db or ""):
        return "unavailable: fed-docs.db not present on this box"
    return "present — citation lookup not linked yet"


def build_extract(*, tokens: list, index_path: str | None = None,
                  fed_report: str = DEFAULT_FED_REPORT,
                  structurizr_ws: str = DEFAULT_STRUCTURIZR_WS,
                  fed_docs_db: str = DEFAULT_FED_DOCS_DB,
                  card: dict | None = None,
                  paths: list | None = None,
                  merged_lookup=None,
                  project_slug: str | None = None,
                  card_allowlist: dict | None = None,
                  card_allowlist_path: str | None = DEFAULT_CARD_ALLOWLIST,
                  entitled: bool = False,
                  public_metadata_only: bool = False) -> dict:
    """Assemble the extract dict. Never raises on bad sources (unavailable)."""
    # Expand at call time. DEFAULT_INDEX is fixed when this module is
    # imported, so a later HOME (a temp dir in tests, a different box
    # user) would otherwise still point at the importer's home.
    if index_path is None:
        index_path = os.path.expanduser("~/.swarph/codegraph/index.db")
    merged_override = merged_lookup
    tokens = [_normalize_token(t) for t in (tokens or [])]
    tokens = [t for t in tokens if t and is_lookup_token(t)]
    fed_docs = fed_docs_state(fed_docs_db)
    if project_slug is None and card and not public_metadata_only:
        project_slug = card_project_slug(card)
    if card_allowlist is None:
        card_allowlist = load_card_allowlist(card_allowlist_path)
    # A missing file is not a sqlite open. Name the cause. A file that is
    # present and unreadable still surfaces the sqlite error below.
    if not os.path.isfile(index_path):
        return {"index": {"status": (
            "unavailable: no local codegraph index on this box;"
            " the codegraph relay exists")},
            "tokens": tokens, "fed_docs": fed_docs}
    try:
        con = open_ro_index(index_path)
    except sqlite3.Error as exc:
        return {"index": {"status": f"unavailable: {exc}"}, "tokens": tokens,
                "fed_docs": fed_docs}
    try:
        bad = probe_index(con)
        if bad is not None:
            return {"index": {"status": f"unavailable: {bad}"},
                    "tokens": tokens, "fed_docs": fed_docs}
        registry = repo_registry(con)
        visible, withheld = split_visible(
            registry, project_slug, card_allowlist, entitled=entitled)
        # Allowlist entries (entitlement-gated: no oracle) plus card-named
        # `swarph-...` names the registry lacks.
        _allow_entries = (((card_allowlist or {}).get(project_slug) or [])
                          if entitled else [])
        missing_repos = sorted(
            {r for r in _allow_entries
             if isinstance(r, str) and r and r not in registry}
            | set(card_named_missing_repos(card, registry)))
        syms, routes = [], []
        withheld_hits: dict = {}

        # On screen the withheld repos are named, so a place inside a copy of
        # one is left out. In a post the gap itself would name the repo.
        def _copied(row):
            return not public_metadata_only and _path_withholds(row.get("file_path"), withheld)

        def _add_sym(s: dict):
            if _copied(s):
                return
            if s["id"] not in {x["id"] for x in syms}:
                s["callers"] = caller_count(con, s["id"], visible)
                syms.append(s)

        for tok in tokens[:MAX_AUTO_TOKENS]:
            for s in find_symbols(con, tok, visible) or find_files(con, tok, visible):
                _add_sym(s)
            if not public_metadata_only:
                for repo, test_only in withheld_symbol_repos(con, tok, withheld).items():
                    withheld_hits.setdefault(tok, {})[repo] = test_only
            for r in find_routes(con, tok, visible):
                if r["name"] in {x["name"] for x in routes} or _copied(r):
                    continue
                sid = r.pop("id")
                if registry[r["repo"]]["visibility"] != "public":
                    r["callers"] = caller_count(con, sid, visible)
                routes.append(r)
        for parg in (paths or [])[:MAX_AUTO_TOKENS]:
            for s in find_symbols_by_path(con, parg, visible):
                _add_sym(s)
        repos_hit = sorted({row["repo"] for row in [*syms, *routes]})
    finally:
        try:
            con.close()
        except Exception:
            pass
    # Shape-only federation half: header stamp + `Layer N:` lines only.
    # Do not open private checkouts or read their deployment metadata to post.
    metadata_repos = [r for r in repos_hit
                      if not public_metadata_only or registry[r]["visibility"] == "public"]
    struct = read_structurizr(structurizr_ws, metadata_repos)
    fed = read_fed_report(fed_report)
    report_commits = fed.get("repo_commits") or {}
    pins = {}
    for repo in metadata_repos:
        reg = registry.get(repo) or {}
        path = reg.get("path")
        described = report_commits.get(repo)
        pin = {"sha": indexed_sha(path),
               "indexed_at": reg.get("indexed_at"),
               "report_sha": described}
        if merged_override is None:
            trust = read_ref_trust(
                path, reg.get("slug") if isinstance(reg.get("slug"), str) else None)
            trust["report_sha"] = described
            pin["ref_trust"] = trust
            pin["merged_at"] = trust.get("merged_at") if trust.get("trusted") else None
        else:
            pin["merged_at"] = merged_override(path)
        pins[repo] = pin
    # repo_commits names every stamped repo, including withheld ones.
    # Do not return that map past the pin loop (card #1436).
    if isinstance(fed, dict):
        fed.pop("repo_commits", None)
    fed_build = (_stamp_time(fed.get("generated"))
                 if fed.get("status") == "ok" else None)
    return {
        "index": {"status": "ok", "path": index_path},
        "tokens": tokens, "paths": list(paths or []),
        "symbols": syms, "routes": routes,
        "repos_hit": repos_hit, "withheld_hits": withheld_hits,
        "visible": visible, "withheld": withheld, "registry": registry,
        "project_slug": project_slug, "missing_repos": missing_repos,
        "entitled": bool(entitled),
        "federation_report": fed, "structurizr": struct,
        "fed_build": fed_build,
        "fed_docs": fed_docs,
        "pins": pins,
        "card": ({"id": card.get("id"), "title": card.get("title")}
                 if card else None),
        **({"card_tokens": extract_card_tokens(card)} if card and public_metadata_only else {}),
    }


def _parse_instant(s) -> "datetime.datetime | None":
    """A timestamp as an aware UTC instant; None when unusable."""
    import datetime as _dt
    if not s or not isinstance(s, str):
        return None
    t = s.strip()
    if t[-1:] in ("Z", "z"):
        t = t[:-1] + "+00:00"
    try:
        d = _dt.datetime.fromisoformat(t)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return d.astimezone(_dt.timezone.utc)


def is_stale_fed_build(fed_build, merged_at) -> bool | None:
    """True when the federation build predates the repo merge (None if unknown)."""
    fb, mg = _parse_instant(fed_build), _parse_instant(merged_at)
    return None if fb is None or mg is None else fb < mg


def _ref_names(pin: dict) -> str:
    """``; report described <sha>; compared <ref>@<sha>`` for a real read."""
    trust = pin.get("ref_trust")
    if not isinstance(trust, dict):
        return ""
    described = trust.get("report_sha") or pin.get("report_sha") or "no commit"
    ref = trust.get("ref") or COMPARED_REF
    sha = trust.get("ref_sha")
    compared = f"{ref}@{sha}" if sha else ref
    return f"; report described {described}; compared {compared}"


def render(ex: dict, max_lines: int = DEFAULT_MAX_LINES,
           post_safe: bool = False, citations: bool = False,
           as_of: str | None = None) -> str:
    """Render the extract text; post-safe mode names no withheld/missing repo."""
    cut_notes: list = []
    if post_safe:
        ex = _posted_extract(ex)
    pins = ex.get("pins", {})

    def private(row):
        return post_safe and row["repo"] not in ex["registry"]

    def caller_label(row):
        n = row.get("callers")
        return (FLOOR_CALLERS if n == 0 else
                f"{n} callers" if isinstance(n, int) else
                "callers unavailable: count query failed")

    def location(row):
        loc = f"{row['file_path']}:{row['start_line']}"
        if not citations:
            return loc
        if private(row):
            return f"code:{row['repo']}/{loc}"
        sha = (pins.get(row["repo"]) or {}).get("sha")
        return f"code:{row['repo']}/{loc}@{sha or 'unpinned'}"

    head = ["# dev extract (card #1410, #559 phase 2) — pinned, small, dry-run-safe"]
    if ex.get("card"):
        head.append(f"subject: card #{ex['card'].get('id')}: "
                    f"{(ex['card'].get('title') or '')[:100]}")
    _shown_targets = list(ex.get("tokens", [])) + list(ex.get("paths", []))
    head.append(f"targets: {', '.join(_shown_targets) or '(none resolved)'}")
    head.append("")
    idx = ex.get("index", {})
    if idx.get("status") != "ok":
        _detail = (idx.get("status") or "unavailable").partition(
            "unavailable:")[2].strip() or idx.get("status", "unavailable")
        checked = f" (codegraph as of {as_of}, check time)" if as_of else ""
        head.append(f"index unavailable: {_detail}{checked}")
    else:
        head.append("## codegraph half (index.db, READ-ONLY)")
        if as_of:
            head.append(f"as of {as_of}; indexed times below")
        # One coverage line always (index ok); post-safe uses the generic
        # wording (no withheld names in posts).
        _cov_names = (", ".join(ex.get("withheld", []) or [])
                      if not post_safe else "")
        if _cov_names:
            head.append(
                f"index coverage is partial: withheld {_cov_names} can have "
                "0 rows for a whole main module (card #1404); a visible match "
                "is the indexed copy, not evidence the deployed code is here")
        else:
            head.append(
                "index coverage is partial: a withheld repo's main module can "
                "have 0 rows (card #1404); a visible match is the indexed "
                "copy, not evidence the deployed code is here")
        # Post-safe: no missing-repo lines at all — a posted body naming a
        # nonexistent repo must read the same as one naming a real private
        # repo (no existence oracle).
        for repo in ([] if post_safe else ex.get("missing_repos", [])):
            head.append(f"repo {repo} is not in the index")
        routes = ex.get("routes", [])
        symbols = ex.get("symbols", [])
        shown_symbols = symbols[:ROW_LIMIT - int(bool(citations and routes))]
        route_room = ROW_LIMIT - len(shown_symbols) if citations else ROW_LIMIT
        shown_routes = routes[:route_room]
        if citations:
            unpinned = sum(not (pins.get(row["repo"]) or {}).get("sha")
                           for row in [*shown_symbols, *shown_routes] if not private(row))
            if unpinned:
                head.append(f"unpinned code entries: {unpinned} "
                            "(no indexed SHA; before output clipping)")
        for s in shown_symbols:
            loc = location(s)
            callers = caller_label(s)
            head.append(f"- {s['name']} [{s['kind']}] {s['repo']} {loc} — {callers}")
            if s.get("signature"):
                head.append(f"  sig: {s['signature'][:120]}")
            # Gateway-copy note (#1404/#1410): only for this path shape and
            # only while mesh-gateway is withheld (else the warning is false).
            if (s.get("repo") == "swarph-cli"
                    and "swarph_cli/gateway/" in (s.get("file_path") or "")
                    and "mesh-gateway" in (ex.get("withheld") or [])):
                head.append("  swarph-cli gateway copy; "
                             "the deployed gateway is a withheld repo")
        if not ex.get("symbols"):
            head.append("no symbol resolved" + (" (floor: 0 index matches)" if citations else ""))
        if len(symbols) > len(shown_symbols):
            cut_notes.append(f"symbols cut after {len(shown_symbols)}")
        for tok in ex.get("tokens", []):
            # Post-safe: dropped entirely (each names a withheld repo).
            _hits = {} if post_safe else (ex.get("withheld_hits") or {}).get(tok, {})
            for repo, test_only in sorted(_hits.items()):
                if test_only:
                    head.append(
                        f"- {tok}: also defined in withheld {repo} "
                        "(test code); the deployed copy may differ")
                else:
                    head.append(f"- {tok}: also defined in withheld {repo}; "
                                 "the deployed copy may differ")
        head.append("")
        if routes:
            head.append("routes:" if post_safe and all(private(r) for r in shown_routes)
                        else "routes + params:")
            for r in shown_routes:
                if private(r):
                    head.append(f"- {r['name']} [route] {r['repo']} {location(r)} — {caller_label(r)}")
                    continue
                head.append(f"- {r['name']} {r['repo']} "
                             f"{location(r)}"
                             + (f" params: {r['signature'][:100]}" if r.get("signature") else ""))
            if citations and len(routes) > route_room:
                cut_notes.append(f"routes cut after {route_room}")
        else:
            head.append(f"routes: {FLOOR_ROUTES}")
        head.append("")
        head.append("pins (per repo: indexed sha + index time):")
        for repo, p in ex.get("pins", {}).items():
            sha = p.get("sha") or "sha unavailable: .codegraph/indexed_origin_main missing"
            head.append(f"- {repo}: {sha} @ {p.get('indexed_at') or 'index time unavailable'}")
    head.append("")
    head.append("## federation half (READ-ONLY)")
    if as_of:
        head.append(f"as of {as_of}; federation build time below")
    fed = ex.get("federation_report", {})
    st = ex.get("structurizr", {})
    # The federation half prints the report stamp + `Layer N:` lines, or
    # the report's own unavailable line.
    if fed.get("status") != "ok":
        head.append(f"federation-report: {fed.get('status', 'unavailable')}")
    else:
        head.append(f"build: {ex.get('fed_build') or 'unavailable: no header stamp'} "
                    "(federation-report.txt header stamp = nightly 04:45 build)")
        layers = fed.get("layers", [])
        for layer in (layers[:ROW_LIMIT] if citations else layers):
            head.append(layer)
        if citations and len(layers) > ROW_LIMIT:
            cut_notes.append(f"federation layers cut after {ROW_LIMIT}")
        if not fed.get("layers"):
            head.append("federation layers: unavailable "
                        "(floor: report has no Layer lines)")
        if fed.get("cut"):
            cut_notes.append(f"fed-report scanned first {FED_REPORT_LINE_CAP} lines")
    if st.get("status") != "ok":
        head.append(f"structurizr: {st.get('status', 'unavailable')}")
    else:
        if st.get("deploy_units"):
            head.append(f"deploy units: {', '.join(st['deploy_units'])}")
        else:
            head.append("deploy units: unavailable (floor: no group-tagged container matched)")
    # Reserved tail (never cut away by the cap): WITHHELD, fed-docs, freshness.
    tail = [""]
    withheld = ex.get("withheld", [])
    if withheld:
        _tail_detail = (
            f"{len(withheld)} repos ({POST_SAFE_WITHHOLD_TAIL})"
            if post_safe else
            f"{', '.join(withheld)} ({WITHHOLD_REASON} — "
            "same public+allowlist composition as "
            "codegraph._visible_repos, caller replaced by the card's "
            "project slug; full list in --json)")
        tail.append(f"WITHHELD: {_tail_detail}")
    _fed_docs = ex.get("fed_docs") or \
        "unavailable: fed-docs state not recorded"
    if isinstance(_fed_docs, str) and _fed_docs.startswith("unavailable"):
        _link = ("absent on this box, "
                 "so citations beyond the subject card are not linked yet")
    else:
        _link = ("present on this box, "
                 "but citations beyond the subject card are not linked yet")
    tail.append(f"fed-docs.db: {_fed_docs} "
                f"(cards/docs/memories citation index — {_link})")
    tail.append("")
    tail.append("freshness (STALE when fed build < last repo.merged):")
    for repo, p in ex.get("pins", {}).items():
        merged = p.get("merged_at")
        fb = ex.get("fed_build")
        names = _ref_names(p)
        trust = p.get("ref_trust")
        if isinstance(trust, dict) and not trust.get("trusted"):
            reason = trust.get("reason") or "local ref is not trusted"
            tail.append(f"- {repo}: not fresh ({reason}){names}")
            continue
        if not fb:
            tail.append(f"- {repo}: freshness unavailable (no federation build time)"
                        f"{names}")
        elif not merged:
            tail.append(f"- {repo}: freshness unavailable "
                        "(last repo.merged unknown for this repo)"
                        f"{names}")
        else:
            stale = is_stale_fed_build(fb, merged)
            report_sha = p.get("report_sha")
            ref_sha = None
            if isinstance(trust, dict):
                report_sha = trust.get("report_sha") or report_sha
                ref_sha = trust.get("ref_sha")
            if stale is None:
                tail.append(f"- {repo}: freshness unavailable "
                            "(unparseable federation-build or repo.merged time)"
                            f"{names}")
            elif stale:
                tail.append(f"- {repo}: STALE (federation build {fb} older than "
                            f"last repo.merged {merged}; merge-time is an "
                            f"origin/main-HEAD proxy){names}")
            elif isinstance(trust, dict) and not _same_commit(report_sha, ref_sha):
                # Same commit, and only that, reads fresh. A commit dated
                # before the report and pushed after it is not fresh.
                tail.append(f"- {repo}: not fresh "
                            "(report commit differs from the ref commit)"
                            f"{names}")
            else:
                tail.append(f"- {repo}: fresh (federation build {fb} >= "
                            f"last repo.merged {merged}){names}")
    if len(head) + len(tail) + (1 if cut_notes else 0) > max_lines:
        cut_notes.append(f"output capped at {max_lines} lines "
                         "(render budget; freshness + withheld kept)")
        room = max(0, max_lines - len(tail) - 1)
        lines = head[:room] + [f"cut: {'; '.join(cut_notes)}"] + tail
    else:
        lines = head + tail
        if cut_notes:
            lines += ["", f"cut: {'; '.join(cut_notes)}"]
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="swarph board cards dev-extract",
        description="Build a pinned dev extract joining the codegraph and "
                    "federation halves for a card. Prints only with "
                    "--print-only (or when no --card is given); with --card "
                    "and without --print-only it posts the extract onto the "
                    "card via `cards say`. Nothing is ever deployed.")
    ap.add_argument("--card", type=int, default=None,
                    help="card id: token source + post target (without "
                         "--print-only the extract is POSTED to this card)")
    ap.add_argument("--symbol", action="append", default=[],
                    help="explicit target symbol name (repeatable)")
    ap.add_argument("--path", action="append", default=[],
                    help="explicit target file path, optionally with :line "
                         "(repeatable; matches symbol file_path, not names)")
    ap.add_argument("--index", default=DEFAULT_INDEX)
    ap.add_argument("--fed-report", default=DEFAULT_FED_REPORT)
    ap.add_argument("--structurizr-ws", default=DEFAULT_STRUCTURIZR_WS)
    ap.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    ap.add_argument("--print-only", action="store_true",
                    help="dry-run: print the extract, post nothing")
    ap.add_argument("--json", action="store_true")
    return ap
