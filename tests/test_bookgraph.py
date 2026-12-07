"""BookGraph: pattern extraction, resolution against the library and the Anna's catalog, graph and HTML export."""
import io
import json

import pytest

from mouseion import annas_catalog as A
from mouseion.db import RefDatabase
from mouseion.kb import bookgraph as B
from mouseion.kb.store import open_kb, open_library
from mouseion.models import Author, Reference

TEXT = ("As Whitehead argued (Whitehead 1929, p. 12), process is fundamental. Kant's Critique of Pure Reason "
        "set the terms; later, Borges, in \"The Library of Babel\", imagined an infinite library. "
        "The view of Whitehead and Russell (Whitehead and Russell, 1910) was logicist. In 1910 nothing else.")


def test_patterns_find_author_year_possessive_and_quoted():
    got = {(m["author"], m["title"], m["year"]) for m in B.extract_patterns(TEXT)}
    assert ("Whitehead", "", 1929) in got
    assert ("Whitehead and Russell", "", 1910) in got
    assert ("Kant", "Critique of Pure Reason", None) in got
    assert ("Borges", "The Library of Babel", None) in got
    assert all(m["context"] for m in B.extract_patterns(TEXT))


def test_patterns_skip_sentence_words_and_short_titles():
    got = B.extract_patterns('The "Fo" sign. This "is quoted text here" too. (See 1990)')
    assert got == []


@pytest.fixture()
def env(tmp_path):
    refs = {
        "src": Reference(title="Essays on Process and Logic", year=1990, authors=[Author(family="Smith")]),
        "pr": Reference(title="Process and Reality", year=1929, authors=[Author(family="Whitehead")]),
    }
    with RefDatabase(path=str(tmp_path / "refs.db")) as db:
        ids = {k: db.upsert(r) for k, r in refs.items()}
    lib, kb = open_library(str(tmp_path / "refs.db")), open_kb(str(tmp_path / "kb.db"))
    kb.execute("INSERT INTO chunks (ref_id, page, ord, text) VALUES (?, 3, 0, ?)", (ids["src"], TEXT))
    kb.commit()
    cat = A.open_catalog(tmp_path / "c.db", write=True)
    A.ingest(cat, A.rows_from_dat(io.StringIO(
        "ID,MD5,Title,Author,Year,Extension\n"
        "1,0123456789abcdef0123456789abcdef,Critique of Pure Reason,Immanuel Kant,1781,pdf\n"), "libgenrs_fiction"))
    A.finalize(cat)
    return lib, kb, cat, ids


def test_scan_resolves_library_then_catalog(env):
    lib, kb, cat, ids = env
    r = B.scan(lib, kb, ids["src"], catalog=cat)
    assert r["status"] == "ok" and r["mentions"] >= 4 and r["resolved"] >= 2
    by = {c["title"]: c for c in B.cites(kb, ids["src"])}
    assert by["Process and Reality"]["resolved"] and by["Process and Reality"]["pages"] == [3]
    assert by["Critique of Pure Reason"]["id"] == "annas:0123456789abcdef0123456789abcdef"
    assert not by["The Library of Babel"]["resolved"]          # kept by name


def test_rescan_replaces_and_cited_by_finds_sources(env):
    lib, kb, cat, ids = env
    B.scan(lib, kb, ids["src"], catalog=cat)
    n1 = kb.execute("SELECT count(*) FROM book_mentions").fetchone()[0]
    B.scan(lib, kb, ids["src"], catalog=cat)
    assert kb.execute("SELECT count(*) FROM book_mentions").fetchone()[0] == n1
    hits = B.cited_by(kb, "kant")
    assert hits and hits[0]["ref_id"] == ids["src"]


def test_graph_and_html(env, tmp_path):
    lib, kb, cat, ids = env
    B.scan(lib, kb, ids["src"], catalog=cat)
    g = B.graph(lib, kb)
    assert any(n["source"] and n["year"] == 1990 for n in g["nodes"])
    assert any(e["target"] == f"library:{ids['pr']}" for e in g["edges"])
    out = B.export_html(g, str(tmp_path / "g.html"))
    doc = (tmp_path / "g.html").read_text(encoding="utf-8")
    assert out["edges"] == len(g["edges"]) and "BookGraph" in doc and "</script>" in doc
    data = doc.split("const G=", 1)[1].split(";const svg", 1)[0]
    assert json.loads(data)["nodes"]


def test_llm_extractor_keeps_only_titles_present_in_the_passage(monkeypatch):
    import httpx

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": json.dumps({"works": [
                {"title": "The Library of Babel", "author": "Borges"},
                {"title": "An Invented Book", "author": "Nobody"}]})}}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    got = B.llm_extractor(url="http://x", model="m")(TEXT)
    assert [m["title"] for m in got] == ["The Library of Babel"] and got[0]["how"] == "llm"


def test_mcp_tool_listed():
    from mouseion.kb import mcp_server as M
    assert "bookgraph" in M.tools(None, None)
