"""Card locations on a synthetic codegraph. All board reads and writes are local fixtures."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from swarph_cli.commands import board, dev_extract as de


@pytest.fixture
def graph(tmp_path, monkeypatch, capsys):
    db = tmp_path / "graph.db"
    report = tmp_path / "report"
    workspace = tmp_path / "model.json"
    rules = tmp_path / "allow.json"
    allowed = {"orchard": ["plum-kit", "pear-kit"], "bakery": ["loaf-kit"]}
    rules.write_text(json.dumps(allowed))
    names = ("garden", "plum-kit", "pear-kit", "loaf-kit")
    with closing(sqlite3.connect(db)) as con, con:
        con.executescript("""
            CREATE TABLE repos(name PRIMARY KEY, slug, path, visibility, indexed_at, mode);
            CREATE TABLE symbols(id INTEGER PRIMARY KEY, repo, name, kind, file_path,
                                 start_line, qualified_name, docstring, signature, name_search);
            CREATE TABLE edges(src_symbol, dst_symbol, edge_type, repo);
        """)
        for name in names:
            checkout = tmp_path / ("checkout-" + name)
            pin = checkout / ".codegraph" / "indexed_origin_main"
            pin.parent.mkdir(parents=True)
            pin.write_text("b" * 40)
            con.execute("INSERT INTO repos VALUES(?,?,?,?,?,?)",
                        (name, "fixture/" + name, str(checkout),
                         "public" if name == "garden" else "private", "stamp", "full"))

        def symbol(i, repo, name, kind, path, line, signature=""):
            con.execute("INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (i, repo, name, kind, path, line, "scope." + name,
                         "doc canary" if repo != "garden" else "", signature, name))

        symbol(1, "garden", "gather", "function", "lib/sun.py", 2, "def gather(day):")
        symbol(2, "plum-kit", "gather", "function", "lib/tree.py", 19,
               "def gather(seed='canary'): # private note")
        symbol(3, "pear-kit", "GET /fruit", "route", "api/endpoint.py", 8, "kind=canary")
        symbol(4, "loaf-kit", "gather", "function", "lib/flour.py", 7, "def gather(flour):")
        symbol(5, "loaf-kit", "knead", "function", "private/dough.py", 6)
        symbol(6, "pear-kit", "flavor", "variable", "lib/seed.py", 1, "flavor = 'canary'")
        symbol(7, "plum-kit", "cut", "method", "src/basket.py", 4)
        symbol(8, "plum-kit", "basket.py", "file", "src/basket.py", 1)
        symbol(9, "pear-kit", "sort_fruit", "function", "tools/basket.py", 11)
        symbol(10, "pear-kit", "pick", "function", "tools/basket.py", 7)
        symbol(11, "loaf-kit", "basket", "function", "hidden/shadow.py", 1)
        symbol(12, "garden", "gather.py", "file", "lib/gather.py", 1)
        symbol(13, "garden", "basket.old.py", "file", "lib/basket.old.py", 1)
        symbol(14, "garden", "alias", "function", "loaf-kit/bread.py", 1)
        for i in range(12):
            symbol(20 + i, "garden", "leaf.py", "file", f"d{i}/leaf.py", 1)
        for src, dst in ((1, 2), (6, 2), (4, 2), (2, 3)):
            con.execute("INSERT INTO edges VALUES(?,?,'calls','fixture')", (src, dst))

    report.write_text("# generated 2026-10-10T00:00:00Z\n# repo loaf-kit 1234567 now\n"
                      "# repo plum-kit 9876543 now\nLayer 0:\n")
    containers = [{"name": n, "group": "unit-" + n} for n in names]
    workspace.write_text(json.dumps({"model": {"softwareSystems": [{"containers": containers}]}}))
    card = dict(id=45, title="Example", body="", project_id=8, assignee="reader",
                thread_uuid="th", body_version=1)
    grant = dict(grant_type="board", target="orchard", level="execute", direct=True)
    env = SimpleNamespace(card=card, grant=grant, db=db, rules=rules, allowed=allowed,
                          report=report, workspace=workspace, project_status=200)
    posted = []

    def get(url, *args, **kwargs):
        path = urlsplit(url).path
        if path == "/board/cards/45":
            return 200, card.copy()
        if path == "/board/projects":
            return env.project_status, {"projects": [{"id": 8, "slug": "orchard"},
                                                      {"id": 9, "slug": "bakery"}]}
        if path == "/peers/writer/grants":
            return 200, {"grants": [grant]}
        if path == "/board/cards/45/thread":
            return 200, {"messages": []}
        if path == "/board/cards":
            return 200, {"cards": []}
        raise AssertionError(path)

    def post(url, payload, *args, **kwargs):
        assert urlsplit(url).path == "/board/cards/45/posts"
        assert payload["expected_project_id"] == card["project_id"]
        posted.append(payload["content"])
        return 200, {"id": 1}

    monkeypatch.setattr(board, "_resolve_self_name", lambda *_a, **_kw: "writer")
    monkeypatch.setattr(board, "_resolve_self_with_source", lambda *_a, **_kw: ("writer", "--as"))
    monkeypatch.setattr(board, "_resolve_token", lambda *_a, **_kw: "fixture")
    monkeypatch.setattr(board, "_http_get_json", get)
    monkeypatch.setattr(board, "_post_json", post)
    monkeypatch.setenv("SWARPH_TIMELINE", str(tmp_path / "empty.md"))
    monkeypatch.setattr(de, "DEFAULT_CARD_ALLOWLIST", str(rules))
    monkeypatch.setattr(de, "DEFAULT_POST_ALLOWLIST", str(rules))
    monkeypatch.setattr(de, "read_ref_trust", lambda *a: {"trusted": False, "reason": "fixture"})

    def run(*targets, screen=False, machine=False, path=None):
        args = ["cards", "dev-extract", "--card", "45", "--index", str(db),
                "--fed-report", str(report), "--structurizr-ws", str(workspace)]
        if screen:
            args.append("--print-only")
        if machine:
            args.append("--json")
        if path:
            args.extend(["--path", path])
        for token in targets:
            args.extend(["--symbol", token])
        assert board.run_board(args) == 0
        out = capsys.readouterr().out
        if machine or screen:
            assert not posted
            return json.loads(out) if machine else out
        return posted.pop()

    env.run = run
    env.posted = posted
    return env


def test_private_locations_only(graph):
    args = ("gather", "fruit", "flavor", "loaf-kit")
    text = graph.run(*args)
    data = graph.run(*args, machine=True)
    for result in (text, json.dumps(data)):
        for banned in ("loaf-kit", "flour.py", "canary", "private note",
                       "unit-plum-kit", "unit-pear-kit", "checkout-plum-kit", "9876543"):
            assert banned not in result
        assert "def gather(day):" in result
        assert "unit-garden" not in result and "not shown in posts" in result
    assert "WITHHELD: 1 repos" in text
    assert "code:plum-kit/lib/tree.py:19 — 2 callers" in text
    assert "GET /fruit [route] pear-kit code:pear-kit/api/endpoint.py:8 — 1 callers" in text
    assert "params:" not in text
    assert "code:pear-kit/lib/seed.py:1" in text
    assert "code:garden/lib/sun.py:2@" + "b" * 40 in text
    assert data["withheld_count"] == 1 and not data["withheld_hits"]
    assert "path" not in data["registry"]["garden"]
    assert set(data["pins"]) == set(data["registry"]) == {"garden"}
    rows = [r for r in data["symbols"] + data["routes"] if r["repo"] != "garden"]
    assert rows == [
        dict(repo="plum-kit", name="gather", kind="function", file_path="lib/tree.py",
             start_line=19, callers=2),
        dict(repo="pear-kit", name="flavor", kind="variable", file_path="lib/seed.py",
             start_line=1, callers=0),
        dict(repo="pear-kit", name="GET /fruit", kind="route", file_path="api/endpoint.py",
             start_line=8, callers=1),
    ]


def test_screen_retains_detail(graph):
    for machine in (False, True):
        result = graph.run("gather", "fruit", "flavor", screen=True, machine=machine)
        if machine:
            assert result["withheld_hits"]["gather"] == {"loaf-kit": False}
            assert result["registry"]["plum-kit"]["visibility"] == "private"
            result = json.dumps(result)
        for shown in ("loaf-kit", "seed='canary'", "kind=canary", "unit-plum-kit", "flavor = 'canary'"):
            assert shown in result
        assert "flour.py" not in result


@pytest.mark.parametrize("reason", ["missing", "unreadable", "invalid", "no grant", "group",
                                    "other grant", "other list", "neither", "no project", "no projects",
                                    "unknown project", "conflict", "foreign slug"])
def test_public_only(graph, reason):
    if reason == "missing":
        graph.rules.unlink()
    elif reason == "unreadable":
        graph.rules.unlink()
        graph.rules.mkdir()
    elif reason == "invalid":
        graph.rules.write_text("{")
    elif reason == "no grant":
        graph.grant["level"] = "read"
    elif reason == "group":
        graph.grant["direct"] = False
    elif reason == "other grant":
        graph.grant["target"] = "bakery"
    elif reason == "other list":
        graph.rules.write_text(json.dumps({"bakery": ["plum-kit"]}))
    elif reason == "no project":
        graph.card["project_id"] = None
    elif reason == "unknown project":
        graph.card.update(project_id=99, project_slug="orchard")
    elif reason == "conflict":
        graph.card.update(project_id=9, slug="orchard")
    elif reason == "foreign slug":
        graph.card["slug"] = "bakery"
    elif reason == "neither":
        graph.rules.unlink()
        graph.grant["direct"] = False
    elif reason == "no projects":
        graph.project_status = 503
    for machine in (True, False):
        out = graph.run("gather", "fruit", machine=machine, path="tree.py")
        if machine:
            assert out["withheld_count"] == 3
            out = json.dumps(out)
        else:
            assert "WITHHELD: 3 repos" in out
        assert "def gather(day):" in out
        assert all(word not in out for word in ("plum-kit", "pear-kit", "loaf-kit", "canary"))


@pytest.mark.parametrize("target", ["basket", "basket.py"])
def test_file_locations(graph, target):
    rows = graph.run(target, machine=True)["symbols"]
    assert [(r["file_path"], r["start_line"]) for r in rows] == [
        ("tools/basket.py", 7), ("src/basket.py", 1),
    ]
    text = graph.run(target)
    assert "tools/basket.py:7" in text and "src/basket.py:1" in text
    assert "shadow.py" not in text and "basket.old.py" not in text


def test_symbols_first_and_row_limit(graph):
    assert {r["file_path"] for r in graph.run("gather", machine=True)["symbols"]} == {
        "lib/sun.py", "lib/tree.py"}
    assert len(graph.run("leaf", machine=True)["symbols"]) == de.ROW_LIMIT
    assert not graph.run("bas_et", machine=True)["symbols"]


def test_the_screen_list_opens_no_post(graph, monkeypatch, tmp_path):
    monkeypatch.setattr(de, "DEFAULT_POST_ALLOWLIST", str(tmp_path / "none.json"))
    assert "plum-kit" in graph.run("gather", screen=True)
    for out in (graph.run("gather"), json.dumps(graph.run("gather", machine=True))):
        assert "plum-kit" not in out and "def gather(day):" in out


def test_same_miss(graph):
    # The same target, first present only in a different project, then absent.
    before = graph.run("knead", machine=True)
    assert "no symbol resolved" in graph.run("knead")
    with closing(sqlite3.connect(graph.db)) as con, con:
        con.execute("DELETE FROM symbols WHERE name='knead'")
    after = graph.run("knead", machine=True)
    assert "no symbol resolved" in graph.run("knead")
    for result in (before, after):
        result.pop("bibliography")
    assert before == after

def test_repo_name_misses_are_indistinguishable(graph):
    for name in ("loaf-kit", "absent-kit"):
        data = graph.run(name, machine=True)
        assert not data["tokens"] and not data["symbols"] and not data["routes"]
        assert "targets: (none resolved)" in graph.run(name)


def without_clock(text):
    return [line for line in text.splitlines() if not line.startswith("as of ")]


def add_symbol(graph, repo, name, path):
    with closing(sqlite3.connect(graph.db)) as con, con:
        con.execute("INSERT INTO symbols(repo,name,kind,file_path,start_line,qualified_name,"
                    "docstring,signature,name_search) VALUES(?,?,'function',?,5,?,'','',?)",
                    (repo, name, path, name, name))


@pytest.mark.parametrize("repo", ["plum-kit", "garden"])
@pytest.mark.parametrize("ask", ["symbol", "path"])
def test_a_place_does_not_tell_whether_a_repo_of_that_name_exists(graph, repo, ask):
    """Only the name of the foreign repo changes, the count of hidden ones stays."""
    add_symbol(graph, repo, "loaf_kit", "lib/loaf-kit/oven.py")
    symbols, path = {"symbol": (["loaf_kit"], None), "path": ([], "lib/loaf-kit/oven.py")}[ask]
    seen = []
    for name in ("loaf-kit", "loaf_kit", "rye-kit"):
        with closing(sqlite3.connect(graph.db)) as con, con:
            for table, column in (("repos", "name"), ("symbols", "repo")):
                con.execute(f"UPDATE {table} SET {column}=? WHERE {column} IN ('loaf-kit','loaf_kit')", (name,))
        data = graph.run(*symbols, path=path, machine=True)
        data.pop("bibliography")
        seen.append((without_clock(graph.run(*symbols, path=path)), data))
    assert seen[0] == seen[1] == seen[2]
    assert [(s["repo"], s["file_path"], s["start_line"]) for s in seen[0][1]["symbols"]] == [
        (repo, "lib/loaf-kit/oven.py", 5)]


def test_a_public_place_is_posted_whatever_its_folder_is_called(graph):
    data = graph.run("alias", machine=True, path="loaf-kit/bread.py")
    assert [s["file_path"] for s in data["symbols"]] == ["loaf-kit/bread.py"]
    # On screen, where the hidden repos are named, the copy stays left out.
    assert "loaf-kit/bread.py" not in graph.run("alias", screen=True)


def test_a_repo_far_down_the_list_is_hidden(graph):
    with closing(sqlite3.connect(graph.db)) as con, con:
        con.execute("DELETE FROM repos WHERE name='loaf-kit'")
        con.executemany("INSERT INTO repos(name,visibility) VALUES(?,'public')",
                        [(f"filler-{i}",) for i in range(200)])
        con.execute("INSERT INTO repos(name,visibility) VALUES('loaf-kit','private')")
    data = graph.run("knead", machine=True)
    assert not data["symbols"] and data["withheld_count"] == 1
    assert "no symbol resolved" in graph.run("knead")


def test_a_list_cut_short_shows_nothing(graph):
    assert graph.run("cut", machine=True)["symbols"]
    with closing(sqlite3.connect(graph.db)) as con, con:
        con.executemany("INSERT INTO repos(name,visibility) VALUES(?,'public')",
                        [(f"filler-{i}",) for i in range(5000)])
    for target in ("cut", "gather"):
        data = graph.run(target, machine=True)
        assert not data["symbols"] and not data["registry"]


def test_words_of_the_card_are_echoed_found_or_not(graph):
    graph.card["body"] = "Fix `gather` and `loaf_kit_x` and `absent_name`"
    text = graph.run()
    data = graph.run(machine=True)
    assert "targets: gather, loaf_kit_x, absent_name" in text
    assert data["tokens"] == ["gather", "loaf_kit_x", "absent_name"]
    assert "card_tokens" not in data


def test_freshness_and_deployment(graph, monkeypatch):
    def trust(path, slug):
        assert slug == "fixture/garden"
        return {"trusted": False, "reason": "origin points to fixture/loaf-kit.git"}

    monkeypatch.setattr(de, "read_ref_trust", trust)
    graph.workspace.write_text(json.dumps({"model": {"softwareSystems": [{"containers": [
        {"name": "garden", "group": "unit-loaf-kit"},
        {"name": "plum-kit", "group": "private-host"},
    ]}]}}))
    for machine in (True, False):
        out = str(graph.run("gather", machine=machine))
        assert "loaf-kit" not in out and "private-host" not in out and "checkout-" not in out
        assert "plum-kit" in out

def test_the_rest_of_a_post_does_not_vary_with_a_hidden_name(graph, monkeypatch):
    """Everything around the rows holds the word "loaf"; so may a hidden repo's name."""
    monkeypatch.setattr(de, "read_ref_trust", lambda *_a: {
        "ref": "origin/main", "ref_sha": "c" * 40, "merged_at": "2026-10-09T00:00:00Z",
        "trusted": True, "reason": None})
    graph.report.write_text("# generated 2026-10-10T00:00:00Z loaf\n# repo garden ccccccc now\nLayer 0: loaf\n")
    with closing(sqlite3.connect(graph.db)) as con, con:
        con.execute("UPDATE repos SET indexed_at='loaf' WHERE name='garden'")
        con.execute("INSERT INTO repos VALUES('garden-loaf','fixture/x','','public','loaf','full')")
    seen = []
    for name in ("loaf-kit", "loaf", "orchard", "rye-kit"):
        with closing(sqlite3.connect(graph.db)) as con, con:
            con.execute("UPDATE repos SET name=? WHERE visibility='private' AND name NOT IN ('plum-kit','pear-kit')",
                        (name,))
        data = graph.run("gather", machine=True)
        data.pop("bibliography")
        seen.append(({k: v for k, v in data.items() if k not in ("symbols", "routes")},
                     without_clock(graph.run("gather"))))
    assert all(one == seen[0] for one in seen)
    assert "garden-loaf" in seen[0][0]["registry"] and seen[0][0]["pins"]["garden"]["sha"] == "b" * 40
    assert any("garden: fresh (" in line for line in seen[0][1])


def test_the_gateway_note_does_not_vary_with_a_hidden_name(graph):
    with closing(sqlite3.connect(graph.db)) as con, con:
        con.execute("INSERT INTO repos VALUES('swarph-cli','fixture/s','','public','stamp','full')")
    add_symbol(graph, "swarph-cli", "serve", "src/swarph_cli/gateway/server.py")
    seen = []
    for name in ("mesh-gateway", "rye-kit"):
        with closing(sqlite3.connect(graph.db)) as con, con:
            con.execute("UPDATE repos SET name=? WHERE name IN ('loaf-kit','mesh-gateway')", (name,))
        seen.append(without_clock(graph.run("serve")))
        assert ("deployed gateway is a withheld repo" in graph.run("serve", screen=True)) == (name == "mesh-gateway")
    assert seen[0] == seen[1] and any("a deployed gateway may differ" in line for line in seen[0])


def test_a_post_is_rendered_without_the_hidden_names(graph, monkeypatch):
    """Structural: the renderer cannot compare with what it does not get."""
    rendered = []
    real = de._posted_extract
    monkeypatch.setattr(de, "_posted_extract", lambda ex: rendered.append(real(ex)) or rendered[-1])
    graph.run("gather")
    assert rendered and all("loaf-kit" not in json.dumps(ex, default=str) for ex in rendered)
    assert len(rendered[0]["withheld"]) == 1


def test_path_and_route_details(graph):
    result = graph.run("GET /fruit", path="tree.py:19", machine=True)
    assert result["paths"] == ["tree.py:19"]
    assert result["routes"] and result["symbols"]
    for row in result["routes"] + result["symbols"]:
        assert set(row) == {"repo", "name", "kind", "file_path", "start_line", "callers"}
    for secret in ("canary", "private note", "scope.", "checkout-", "loaf-kit"):
        assert secret not in json.dumps(result)


def test_auto_from_committed_snapshot(graph, monkeypatch):
    build = de.build_extract

    def local(**kwargs):
        kwargs.update(index_path=str(graph.db), fed_report=str(graph.report),
                      structurizr_ws=str(graph.workspace))
        return build(**kwargs)

    monkeypatch.setattr(de, "build_extract", local)
    graph.card["body"] = "Fix `gather` in `basket`"
    board._auto_bibliography(graph.card, "https://example.invalid", "fixture", "writer")
    body, = graph.posted
    assert "plum-kit/lib/tree.py:19" in body and "pear-kit/tools/basket.py:7" in body
    assert "canary" not in body and "loaf-kit" not in body
