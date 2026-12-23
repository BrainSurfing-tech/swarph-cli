"""card #2041: a box with no local codegraph index names that cause.

HOME is pointed at a temp dir after import. The default index path is
resolved at the call, not from the import-time ``DEFAULT_INDEX``.
"""
import sqlite3

from swarph_cli.commands import dev_extract as de

REPOS_DDL = (
    "CREATE TABLE repos(name TEXT PRIMARY KEY, slug TEXT, path TEXT,"
    " visibility TEXT, indexed_at TEXT, mode TEXT)"
)
SYMBOLS_DDL = (
    "CREATE TABLE symbols(id INTEGER PRIMARY KEY, repo TEXT, name TEXT,"
    " kind TEXT, file_path TEXT, start_line INTEGER,"
    " qualified_name TEXT, docstring TEXT, signature TEXT, name_search TEXT)"
)
EDGES_DDL = (
    "CREATE TABLE edges(src_symbol INTEGER, dst_symbol INTEGER,"
    " edge_type TEXT, repo TEXT)"
)

_CAUSE = "no local codegraph index on this box"
_RELAY = "the codegraph relay exists"
_SQLITE = "unable to open database file"


def _slashes(p):
    # #2047: Windows expanduser keeps the "/.swarph/..." suffix, so compare separator-neutral.
    return str(p).replace("\\", "/")


def _sources(tmp_path):
    return {
        "fed_report": str(tmp_path / "no-report"),
        "structurizr_ws": str(tmp_path / "no-ws"),
        "fed_docs_db": str(tmp_path / "no-docs"),
        "card_allowlist": {},
        "merged_lookup": lambda path: None,
    }


def test_missing_home_index_names_the_cause(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # expanduser on Windows (#2047)
    ex = de.build_extract(tokens=["chat_sync"], **_sources(tmp_path))
    status = ex["index"]["status"]
    text = de.render(ex)
    for blob in (status, text):
        assert _CAUSE in blob
        assert _RELAY in blob
        assert _SQLITE not in blob
    assert "## codegraph half" not in text


def test_no_source_status_names_a_local_path(tmp_path, monkeypatch):
    """The extract is posted on cards; a home path carries an account name."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    docs = tmp_path / "fed-docs.db"
    docs.write_bytes(b"")
    ex = de.build_extract(tokens=["chat_sync"], **{**_sources(tmp_path), "fed_docs_db": str(docs)})
    assert ex["fed_docs"].startswith("present")
    texts = [ex["index"]["status"], ex["fed_docs"], de.render(ex),
             de.read_structurizr(str(tmp_path / "no-ws"), [])["status"],
             de.read_fed_report(str(tmp_path / "no-report"))["status"]]
    for text in texts:
        assert _slashes(tmp_path) not in _slashes(text)
        assert tmp_path.name not in text


def test_home_index_present_still_renders_the_codegraph_half(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # expanduser on Windows (#2047)
    db = tmp_path / ".swarph" / "codegraph" / "index.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(str(db))
    con.execute(REPOS_DDL)
    con.execute(SYMBOLS_DDL)
    con.execute(EDGES_DDL)
    con.execute(
        "INSERT INTO repos VALUES (?,?,?,?,?,?)",
        ("swarph-cli", "BrainSurfing-tech/swarph-cli", str(tmp_path / "cli"),
         "public", "2026-12-13T00:00:00+00:00", "full"),
    )
    con.execute(
        "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?,?,?)",
        (1, "swarph-cli", "chat_sync", "function",
         "src/swarph_cli/gateway/server.py", 10, "chat_sync", "",
         "def chat_sync():", ""),
    )
    con.commit()
    con.close()
    ex = de.build_extract(tokens=["chat_sync"], **_sources(tmp_path))
    assert ex["index"]["status"] == "ok"
    assert _slashes(ex["index"]["path"]) == _slashes(db)
    assert any(s["name"] == "chat_sync" for s in ex["symbols"])
    text = de.render(ex)
    assert "## codegraph half (index.db, READ-ONLY)" in text
    assert "chat_sync" in text
    assert _CAUSE not in text
    assert _RELAY not in text
    assert _SQLITE not in text
