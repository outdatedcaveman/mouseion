"""PDF finder via the local Anna's catalog: sure matches only, and a download counts only if its md5 is the catalog's."""
import asyncio
import hashlib
import io
from types import SimpleNamespace

import pytest

from mouseion import annas_catalog as A
from mouseion import annas_fetch as F
from mouseion import pdf_manager as P
from tests.test_annas_catalog import FICTION, LIBGEN_NF, ZLIB

MD5 = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def con(tmp_path):
    c = A.open_catalog(tmp_path / "c.db", write=True)
    for table, text in (("libgenrs_updated", LIBGEN_NF), ("libgenrs_fiction", FICTION), ("zlib_book", ZLIB)):
        A.ingest(c, A.rows_from_dat(io.StringIO(text), table))
    A.finalize(c)
    return c


def ref(**kw):
    base = {"doi": None, "isbn": None, "title": None, "authors": [], "year": None}
    base.update(kw)
    return SimpleNamespace(**base)


def author(family):
    return SimpleNamespace(family=family, given="")


def test_isbn_is_an_exact_match(con):
    got = F.candidates(ref(isbn="0521067910", title="Principia mathematica"), con)
    assert [c["md5"] for c in got] == [MD5] and got[0]["match"] == "identifier"


def test_title_needs_the_author_too(con):
    ok = F.candidates(ref(title="Principia Mathematica, Vol. 1", authors=[author("Whitehead")], year=1910), con)
    assert [c["md5"] for c in ok] == [MD5] and ok[0]["match"] == "title+author"
    assert F.candidates(ref(title="Principia Mathematica, Vol. 1", authors=[author("Newton")]), con) == []


def test_only_pdfs_and_not_loose_titles(con):
    assert F.candidates(ref(title="Mrs Dalloway", authors=[author("Woolf")]), con) == []      # epub
    assert F.candidates(ref(title="Mathematica", authors=[author("Whitehead")]), con) == []


def test_no_catalog_means_no_candidates(monkeypatch, tmp_path):
    monkeypatch.setenv("MOUSEION_ANNAS_CATALOG", str(tmp_path / "missing.db"))
    assert F.candidates(ref(title="Principia Mathematica")) == []


def test_download_links_from_a_mirror_page():
    html = ('<a href="/get.php?md5=abc&key=K">GET</a><a href="https://cloudflare-ipfs.com/ipfs/Qm1">Cloudflare</a>'
            '<a href="/about">About</a>')
    assert F.download_links(html, "https://libgen.li/ads.php?md5=abc") == [
        "https://libgen.li/get.php?md5=abc&key=K", "https://cloudflare-ipfs.com/ipfs/Qm1"]


class FakeResp:
    def __init__(self, text):
        self.status_code, self.text, self.url = 200, text, "https://m.example/ads.php?md5=x"
        self.headers = {"content-type": "text/html"}


class FakeClient:
    async def get(self, url, timeout=None):
        return FakeResp('<a href="/get.php?md5=x">GET</a>')


@pytest.mark.parametrize("payload, expect", [(b"%PDF-1.4 the right book", True), (b"%PDF-1.4 another file", False)])
def test_fetch_keeps_only_the_md5_it_asked_for(monkeypatch, tmp_path, payload, expect):
    want = hashlib.md5(b"%PDF-1.4 the right book").hexdigest()
    monkeypatch.setenv("MOUSEION_MD5_MIRRORS", "https://m.example/ads.php?md5={md5}")

    async def fake_stream(client, url, dest, follow_html_links=True, headers=None):
        dest.write_bytes(payload)
        return True

    monkeypatch.setattr(P, "_stream_download", fake_stream)
    dest = tmp_path / "x.pdf"
    assert asyncio.run(F.fetch_md5(FakeClient(), want, dest)) is expect
    assert dest.exists() is expect


def test_an_existing_pdf_is_never_overwritten_or_removed(monkeypatch, tmp_path):
    monkeypatch.setenv("MOUSEION_MD5_MIRRORS", "https://m.example/ads.php?md5={md5}")

    async def fake_stream(client, url, dest, follow_html_links=True, headers=None):
        dest.write_bytes(b"%PDF-1.4 wrong")
        return True

    monkeypatch.setattr(P, "_stream_download", fake_stream)
    dest = tmp_path / "x.pdf"
    dest.write_bytes(b"%PDF-1.4 " + b"x" * 2000)
    before = dest.read_bytes()
    assert asyncio.run(F.fetch_md5(FakeClient(), MD5, dest)) is False
    assert dest.read_bytes() == before and not (tmp_path / "x.pdf.part").exists()
    dest.write_bytes(b"tiny")             # a stub smaller than a PDF may be replaced, but only by the right bytes
    assert asyncio.run(F.fetch_md5(FakeClient(), MD5, dest)) is False
    assert dest.read_bytes() == b"tiny"


def test_pdf_finder_asks_the_catalog_before_the_dead_website():
    from pathlib import Path
    src = Path(P.__file__).read_text(encoding="utf-8")
    assert src.index("Strategy 7.5: Anna's Archive through Mouseion's own catalog") < src.index("Strategy 8: Anna's")
