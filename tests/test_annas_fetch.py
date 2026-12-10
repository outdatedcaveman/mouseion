"""PDF finder via the local Anna's catalog: sure matches only, and a download counts only if its md5 is the catalog's."""
import asyncio
import hashlib
import io
import json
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


# ---- daily budget: the mirrors must never see more than the router allows ----

class Router:
    def __init__(self, slots):
        self.slots, self.reports = slots, []

    async def acquire(self, api, max_wait=10.0):
        assert api == F.QUOTA_API
        if self.slots <= 0:
            return False
        self.slots -= 1
        return True

    def report(self, api, code, ok):
        self.reports.append((code, ok))


class CodeClient:
    def __init__(self, code):
        self.code, self.calls = code, 0

    async def get(self, url, timeout=None):
        self.calls += 1
        r = FakeResp("")
        r.status_code = self.code
        return r


@pytest.fixture(autouse=True)
def _fresh_blocks():
    F._blocked.clear()
    yield
    F._blocked.clear()


def test_a_spent_budget_pauses_instead_of_asking(monkeypatch, tmp_path):
    monkeypatch.setenv("MOUSEION_MD5_MIRRORS", "https://m.example/ads.php?md5={md5}")
    client = CodeClient(200)
    with pytest.raises(F.QuotaPaused):
        asyncio.run(F.fetch(client, MD5, tmp_path / "x.pdf", Router(0)))
    assert client.calls == 0


def test_blocked_or_down_mirrors_are_trouble_not_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("MOUSEION_MD5_MIRRORS", "https://a.example/{md5},https://b.example/{md5}")
    assert asyncio.run(F.fetch(CodeClient(429), MD5, tmp_path / "x.pdf", Router(10))) == "trouble"
    assert asyncio.run(F.fetch(CodeClient(404), MD5, tmp_path / "x.pdf", Router(10))) == "absent"


def test_a_mirror_that_keeps_blocking_is_skipped(monkeypatch, tmp_path):
    monkeypatch.setenv("MOUSEION_MD5_MIRRORS", "https://a.example/{md5}")
    client, router = CodeClient(403), Router(100)
    for _ in range(5):
        asyncio.run(F.fetch(client, MD5, tmp_path / "x.pdf", router))
    assert client.calls == F.BLOCKS_BEFORE_SKIP
    assert all(not ok for _, ok in router.reports) and router.reports[0][0] == 403


def test_the_router_has_a_small_md5_mirror_budget():
    from mouseion.api_router import _DEFAULT_LIMITS
    lim = _DEFAULT_LIMITS[F.QUOTA_API]
    assert lim.per_day <= 1000 and lim.per_min <= 6 and lim.min_interval >= 5


class SweepRouter(Router):
    def __init__(self):
        super().__init__(10)
        self.attempts = []

    def entry_hash(self, ref):
        return "h"

    def was_tried(self, rid, api, eh):
        return False

    def record_attempt(self, rid, api, eh, result):
        self.attempts.append((rid, result))

    def status(self):
        return {F.QUOTA_API: {"day_count": 3, "per_day": 300, "cooldown_s": 0}}

    def can_call(self, api):
        return True

    def flush(self):
        pass


def test_sweep_pauses_on_the_budget_and_never_marks_that_ref_missed(monkeypatch, tmp_path, con):
    import contextlib

    import mouseion.api_router as R
    import mouseion.db as D
    router = SweepRouter()
    refs = []
    for i in range(3):
        r = ref(isbn="0521067910", title="Principia Mathematica")
        r._db_id = f"r{i}"
        refs.append(r)
    monkeypatch.setattr(A, "open_catalog", lambda *a, **k: con)
    monkeypatch.setattr(R, "get_router", lambda: router)
    monkeypatch.setattr(F, "_targets", lambda db, limit: refs)
    saved = []

    class DB(contextlib.AbstractContextManager):
        def __exit__(self, *a):
            return False

        def update_integration_ids(self, rid, **kw):
            saved.append(rid)

    monkeypatch.setattr(D, "RefDatabase", DB)
    monkeypatch.setattr(P, "get_pdf_dir", lambda: tmp_path)
    monkeypatch.setattr(P, "sanitize_filename", lambda r: f"{r._db_id}.pdf")
    monkeypatch.setattr(P, "_tally_bump", lambda *a: None)
    outcomes = iter(["found", "quota"])

    async def fake_fetch(client, md5, dest, router=None, max_wait=120.0):
        o = next(outcomes)
        if o == "quota":
            raise F.QuotaPaused("spent")
        return o

    monkeypatch.setattr(F, "fetch", fake_fetch)
    state = {}
    res = asyncio.run(F.sweep(state=state))
    assert res["status"] == "paused" and res["found"] == 1
    assert router.attempts == [("r0", "hit")] and saved == ["r0"]       # r1 paused: neither miss nor hit
    assert state["status"] == "paused" and state["quota"]["per_day"] == 300


def test_app_has_the_sweep_button_and_endpoints():
    import importlib
    web = importlib.import_module("mouseion.web")
    assert 'id="btn-annas-sweep"' in web._HTML and "refreshAnnasSweep" in web._HTML
    rules = {r.rule for r in web.app.url_map.iter_rules()}
    assert {"/api/pdfs/annas-sweep", "/api/pdfs/annas-sweep/stop"} <= rules


def test_sweep_logs_a_heartbeat_even_without_finds(monkeypatch, tmp_path, con):
    import contextlib

    import mouseion.api_router as R
    import mouseion.db as D
    router = SweepRouter()
    refs = []
    for i in range(3):
        r = ref(title=f"Some unknown book number {i} nobody has")
        r._db_id = f"r{i}"
        refs.append(r)
    monkeypatch.setattr(A, "open_catalog", lambda *a, **k: con)
    monkeypatch.setattr(R, "get_router", lambda: router)
    monkeypatch.setattr(F, "_targets", lambda db, limit: refs)

    class DB(contextlib.AbstractContextManager):
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(D, "RefDatabase", DB)
    monkeypatch.setattr(P, "get_pdf_dir", lambda: tmp_path)
    monkeypatch.setattr(F, "HEARTBEAT_S", 0)
    lines = []
    asyncio.run(F.sweep(progress=lines.append))
    beats = [json.loads(x) for x in lines if '"progress"' in x]
    assert beats and beats[-1]["progress"].endswith("/3") and "quota" in beats[-1]


def test_title_lookup_is_narrow_author_plus_rare_words():
    q = F.title_fts("The Theory of the Leisure Class: an economic study", "veblen")
    assert q.startswith('author:"veblen"') and 'title:"leisure"' in q
    assert '"the"' not in q and '"of"' not in q and q.count("title:") <= 4
    assert F.title_fts("", "") == ""


def test_title_lookup_still_finds_the_book_and_rejects_others(con):
    got = F.candidates(ref(title="Principia Mathematica, Vol. 1", authors=[author("Whitehead")], year=1910), con)
    assert [c["md5"] for c in got] == [MD5]
    assert F.candidates(ref(title="Principia Mathematica, Vol. 1", authors=[author("Newton")], year=1910), con) == []


def test_mirror_menu_links_never_crowd_out_the_get_link():
    """libgen.li ads.php on 2026-12-10: menu links (DOWNLOAD -> '#', 'Libgen' dump lists) came before GET."""
    md5 = "aa4108b63064a58fdceb14decaa86b82"
    base = f"https://libgen.li/ads.php?md5={md5}"
    html = ('<a href="#">DOWNLOAD</a><a href="/dirlist.php?dir=dbdumps">Libgen</a>'
            '<a href="http://libgen.rs/dbdumps/">libgen.rs (gen.lib.rus.ec)</a>'
            '<a href="/index.php?req=fmode:last&topics%5B%5D=l">Libgen</a>'
            f'<a href="setlang.php?md5={md5}&lang=ru">RU</a>'
            f'<a href="get.php?md5={md5}&key=UL555">GET</a>')
    links = F.download_links(html, base)
    assert links[0] == f"https://libgen.li/get.php?md5={md5}&key=UL555"
    assert all("dbdumps" not in u and "fmode" not in u and u != base for u in links)
