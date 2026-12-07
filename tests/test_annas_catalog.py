"""Anna's Archive book catalog: header-mapped ingest of the mirror tables, md5 dedupe, FTS and identifier search."""
import gzip
import io

import pytest

from mouseion import annas_catalog as A

LIBGEN_NF = (
    "ID,Title,VolumeInfo,Series,Periodical,Author,Year,Edition,Publisher,City,Pages,PagesInFile,Language,Topic,"
    "Library,Issue,Identifier,ISSN,ASIN,UDC,LBC,DDC,LCC,Doi,Googlebookid,OpenLibraryID,Commentary,DPI,Color,Cleaned,"
    "Orientation,Paginated,Scanned,Bookmarked,Searchable,Filesize,Extension,MD5,Generic,Visible,Locator\n"
    '1,"Principia Mathematica, Vol. 1",,,,"Whitehead, Alfred North; Russell, Bertrand",1910,,'
    'Cambridge University Press,,,,English,,,,"0521067910, 9780521067911",,,,,,,10.1017/xyz.1,,,,,,,,,,,,'
    "21000000,pdf,0123456789ABCDEF0123456789ABCDEF,,,loc\n"
    "2,Bad row without md5,,,,X,2001,,P,,,,English,,,,,,,,,,,,,,,,,,,,,,,1,pdf,nothex,,,\n"
)
FICTION = ("ID,MD5,Title,Author,Series,Edition,Language,Year,Publisher,Pages,Identifier,GooglebookID,ASIN,Coverurl,"
           "Extension,Filesize,Library,Issue,Locator\n"
           "7,fedcba9876543210fedcba9876543210,Mrs Dalloway,Virginia Woolf,,,English,1925,Hogarth,,,,,,epub,"
           "500000,,,\n")
ZLIB = ("zlibrary_id,date_added,date_modified,extension,filesize,filesize_reported,md5,md5_reported,title,author,"
        "publisher,language,series,volume,edition,year,pages\n"
        "9,,,PDF,0,21000001,,0123456789abcdef0123456789abcdef,Principia Mathematica,Whitehead,CUP,english,,,,"
        "1910,\\N\n")


@pytest.fixture
def con(tmp_path):
    c = A.open_catalog(tmp_path / "c.db", write=True)
    for table, text in (("libgenrs_updated", LIBGEN_NF), ("libgenrs_fiction", FICTION), ("zlib_book", ZLIB)):
        A.ingest(c, A.rows_from_dat(io.StringIO(text), table))
    A.finalize(c)
    return c


def test_isbn10_becomes_isbn13():
    assert A.isbns("0521067910, 9780521067911") == ["9780521067911"]
    assert A._isbn13("080442957X") == "9780804429573"


def test_rows_map_by_header_and_skip_bad_md5():
    rows = list(A.rows_from_dat(io.StringIO(LIBGEN_NF), "libgenrs_updated"))
    assert len(rows) == 1
    r = rows[0]
    assert r["md5"] == "0123456789abcdef0123456789abcdef"
    assert r["title"].startswith("Principia") and r["year"] == 1910 and r["size"] == 21000000
    assert r["isbn"] == "9780521067911" and r["doi"] == "10.1017/xyz.1" and r["ext"] == "pdf"


def test_same_md5_in_two_collections_is_one_row_with_both_sources(con):
    rows = con.execute("SELECT sources FROM books WHERE md5 = '0123456789abcdef0123456789abcdef'").fetchall()
    assert rows == [("libgen_rs,zlib",)]
    assert con.execute("SELECT count(*) FROM books").fetchone()[0] == 2


def test_fulltext_identifier_and_md5_search(con):
    r = A.search("whitehead principia", con=con)
    assert r["match"] == "fulltext" and r["results"][0]["md5"] == "0123456789abcdef0123456789abcdef"
    assert r["results"][0]["url"].endswith("/md5/0123456789abcdef0123456789abcdef")
    assert A.search("978-0-521-06791-1", con=con)["results"][0]["year"] == 1910
    assert A.search("10.1017/XYZ.1", con=con)["match"] == "identifier"
    assert A.search("FEDCBA9876543210FEDCBA9876543210", con=con)["results"][0]["title"] == "Mrs Dalloway"
    assert A.search("woolf", ext="pdf", con=con)["results"] == []
    assert A.search("woolf", ext="epub", con=con)["results"][0]["author"] == "Virginia Woolf"


def test_no_catalog_says_how_to_build(tmp_path, monkeypatch):
    monkeypatch.setenv("MOUSEION_ANNAS_CATALOG", str(tmp_path / "missing.db"))
    r = A.search("anything")
    assert r["status"] == "no_catalog" and "build" in r["hint"]


def test_build_reads_gzipped_parts_and_swaps_in(tmp_path):
    raw = tmp_path / "raw"
    d = raw / A.TORRENT_NAME / "mariadb"
    d.mkdir(parents=True)
    (d / "allthethings.libgenrs_fiction.00000.dat.gz").write_bytes(gzip.compress(FICTION.encode()))
    rep = A.build(raw, tmp_path / "live.db")
    assert rep["books"] == 1 and rep["libgenrs_fiction"] == {"parts": 1, "rows": 1}
    c = A.open_catalog(tmp_path / "live.db")
    assert A.search("dalloway", con=c)["results"][0]["ext"] == "epub"


def test_wanted_selects_only_the_book_tables():
    files = [(1, "mariadb/allthethings.zlib_book.00000.dat.gz", 5), (2, "mariadb/allthethings.zlib_book-schema.sql.gz", 1),
             (3, "mariadb/allthethings.zlib_isbn.00000.dat.gz", 1), (4, "elasticsearch/aarecords__0.json.gz", 9),
             (5, "mariadb/allthethings.libgenrs_updated.00001.dat.gz", 3)]
    assert [k for k, _, _ in A.wanted(files)] == [1, 2, 5]


def test_mcp_tool_is_listed():
    from mouseion.kb import mcp_server as M
    T = M.tools(None, None)
    assert "search_annas" in T


def test_headerless_dump_uses_the_schema_columns():
    schema = "CREATE TABLE `libgenrs_fiction` (\n  `ID` int,\n  `MD5` char(32),\n  `Title` varchar(2000),\n  `Author` text,\n) ;"
    cols = A.schema_columns(schema)
    assert cols == ["ID", "MD5", "Title", "Author"]
    rows = list(A.rows_from_dat(io.StringIO("7,fedcba9876543210fedcba9876543210,Orlando,Virginia Woolf\n"),
                                "libgenrs_fiction", cols))
    assert rows[0]["title"] == "Orlando" and rows[0]["author"] == "Virginia Woolf"


def test_pdf_fetcher_never_uses_dead_or_parked_annas_domains():
    pm = pytest.importorskip("mouseion.pdf_manager")
    bad = ("annas-archive.org", "annas-archive.se", "annas-archive.li", "annas-archive.pm")
    assert pm._ANNAS_MIRRORS and not any(b in m for m in pm._ANNAS_MIRRORS for b in bad)
