"""Find PDFs the other sources missed, through Mouseion's own Anna's Archive catalog (mouseion.annas_catalog).

Anna's live search answers scripts with DDoS-Guard 403s (2026-12-07), so the old website strategy never finds
anything. The catalog already knows, offline, which files exist and their md5. This module:

  candidates  matches a reference to catalog rows: DOI/ISBN through the identifier index (exact), otherwise a
              title full-text search accepted only on a close title match plus the first author's surname
  fetch_md5   downloads a file by md5 from md5-addressed mirror pages (MOUSEION_MD5_MIRRORS, '{md5}' placeholders)
              and keeps it ONLY if the downloaded bytes hash to that md5, so a wrong file can never be filed
  lookup      the pdf_manager strategy (one reference)
  sweep       the backlog: every library reference still without a PDF, including books with only an ISBN or a
              title that the DOI-based sweeps never try. Own attempt ledger ("annas_catalog_v1"). Every mirror
              request takes a slot from api_router's "md5_mirror" budget (MOUSEION_MD5_PER_DAY, default 300/day,
              4/min, 8 s apart, backoff on 403/429); when it is spent the sweep pauses until the next day.

    python -m mouseion.annas_fetch sweep [--limit N] [--dry-run] [--wait]
    python -m mouseion.annas_fetch try <ref_id>
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urljoin

logger = logging.getLogger(__name__)
LEDGER = "annas_catalog_v1"
SOURCE = "Anna's Archive catalog"      # the name in pdf_source_stats.json (same as pdf_manager's strategy 7.5)
EXTS = ("pdf",)
DEFAULT_MIRRORS = (
    "https://libgen.li/ads.php?md5={md5}",
    "https://libgen.la/ads.php?md5={md5}",
    "https://library.lol/main/{md5}",
    "https://libgen.rs/book/index.php?md5={md5}",
)
_LINK_HREF = re.compile(r"(get\.php|/ipfs/|cloudflare|/download|\.pdf(\?|$)|/main/[0-9a-f]{32}/)", re.IGNORECASE)
_LINK_TEXT = re.compile(r"^(get|download|cloudflare|ipfs\.io|pinata|gateway|libgen|option #\d+|slow|fast)\b", re.IGNORECASE)


def mirrors() -> list[str]:
    raw = os.environ.get("MOUSEION_MD5_MIRRORS")
    items = [m.strip() for m in raw.split(",")] if raw else list(DEFAULT_MIRRORS)
    return [m for m in items if "{md5}" in m]


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.split(r"\s*[:.;]\s+", s)[0] if len(s) > 60 else s      # long subtitles vary between editions
    return " ".join(re.findall(r"[a-z0-9]+", s))


def _surname(ref) -> str:
    a = (getattr(ref, "authors", None) or [None])[0]
    fam = getattr(a, "family", "") if a is not None else ""
    return _norm(fam).split(" ")[-1] if fam else ""


def title_ok(want: str, got: str) -> bool:
    from rapidfuzz import fuzz
    w, g = _norm(want), _norm(got)
    if not w or not g:
        return False
    if len(w) < 12:
        return w == g
    return fuzz.token_set_ratio(w, g) >= 92 and fuzz.ratio(w, g) >= 70


def _same_work(want: str, got: str) -> bool:
    from rapidfuzz import fuzz
    return fuzz.partial_ratio(_norm(want), _norm(got)) >= 80


_STOP = frozenset("""a an and the of in on for to from with by at as or is are be its into over under about
    de la le les des du et el los las y en del di il della und der die das von zur zum im""".split())


def title_fts(title: str, surname: str = "", k: int = 4) -> str:
    """A narrow FTS5 expression for the title lookup: the author's surname in the author column and the k longest
    title words (no stopwords) in the title column. Matching every word of the title against 13.5 M rows read the
    doclists of 'the', 'of', 'and' each time and took minutes per reference on the 8 GB PC (2026-12-10)."""
    words = [w for w in dict.fromkeys(_norm(title).split()) if len(w) > 2 and w not in _STOP]
    words = sorted(words, key=len, reverse=True)[:k]
    parts = [f'author:"{surname}"'] if surname else []
    parts += [f'title:"{w}"' for w in words]
    return " AND ".join(parts)


def _year_ok(want, got) -> bool:
    try:
        return not want or not got or abs(int(got) - int(want)) <= 3
    except (TypeError, ValueError):
        return True


def candidates(ref, con: sqlite3.Connection | None = None, n: int = 5) -> list[dict]:
    """Catalog rows that are this reference's file, best first; [] when the catalog is absent or nothing is sure."""
    from mouseion import annas_catalog as A
    own = con is None
    con = con or A.open_catalog()
    if con is None:
        return []
    try:
        out, seen = [], set()

        def add(rows, how):
            for r in rows:
                if r["md5"] not in seen and (r.get("ext") or "").lower() in EXTS:
                    seen.add(r["md5"])
                    out.append({**r, "match": how})

        title = getattr(ref, "title", None)
        ids = [x for x in ([A.doi_of(ref.doi)] if getattr(ref, "doi", None) else []) if x]
        ids += A.isbns(getattr(ref, "isbn", None) or "")
        for code in ids:
            res = A.search(code, n=n, con=con)
            # an identifier is exact; the title check only rejects a mis-catalogued file (ISBN typed on the wrong book)
            add([r for r in res.get("results", []) if not title or not r.get("title")
                 or _same_work(title, r["title"])], "identifier")
        if title and len(out) < n:
            sur = _surname(ref)
            fq = title_fts(title, sur)
            res = A.search(title, n=20, ext="pdf", con=con, fts=fq) if fq else {}
            add([r for r in res.get("results", []) if title_ok(title, r.get("title", ""))
                 and (not sur or sur in _norm(r.get("author", "")))
                 and _year_ok(getattr(ref, "year", None), r.get("year"))], "title+author")
        return out[:n]
    finally:
        if own:
            con.close()


def _md5_file(p: Path) -> str:
    h = hashlib.md5()
    with p.open("rb") as fh:
        for ch in iter(lambda: fh.read(1 << 20), b""):
            h.update(ch)
    return h.hexdigest()


_MD5_IN = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)


def download_links(html: str, base: str) -> list[str]:
    """File links on a mirror page, best first: links whose href looks like a download (get.php, ipfs, /main/<md5>)
    before links that only say so in their text, and a text-only link must name a file (an md5 in its href).
    The page's own menu ('DOWNLOAD' -> '#', 'Libgen' -> dump lists) and links back to the page are dropped: on
    2026-12-10 they came before libgen.li's GET link and used up the two tries per page, so nothing downloaded."""
    from urllib.parse import urldefrag

    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    page = urldefrag(base)[0]
    strong, weak = [], []
    for a in soup.find_all("a", href=True):
        href, text = a["href"].strip(), a.get_text(" ", strip=True)
        if not href or href.startswith("#"):
            continue
        u = urldefrag(urljoin(base, href))[0]
        if not u.startswith("http") or u == page:
            continue
        if _LINK_HREF.search(href):
            strong.append(u)
        elif _LINK_TEXT.search(text) and _MD5_IN.search(href):
            weak.append(u)
    return list(dict.fromkeys(strong + weak))


QUOTA_API = "md5_mirror"   # api_router budget shared by the sweep and pdf_manager strategy 7.5 (see api_router)
HEARTBEAT_S = 60          # the sweep logs its progress this often, so a long run can be judged (2026-12-09: silent 2 h)
BLOCKS_BEFORE_SKIP = 3     # a mirror that blocks this many times in a row is skipped for the rest of the run
DOWNLOADS_PER_PAGE = 2     # download links tried per mirror page (each one costs budget)


class QuotaPaused(Exception):
    """The md5-mirror budget for today is spent (or the mirrors asked us to back off). Not a miss."""


_blocked: dict[str, int] = {}


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    return urlsplit(url).netloc.lower()


async def _polite(router, max_wait: float) -> None:
    if router is not None and not await router.acquire(QUOTA_API, max_wait=max_wait):
        raise QuotaPaused(f"{QUOTA_API} budget spent or cooling down")


def _report(router, host: str, code, ok: bool) -> None:
    if ok:
        _blocked.pop(host, None)
    elif code in (403, 429, 503) or code is None:
        _blocked[host] = _blocked.get(host, 0) + 1
    if router is not None:
        router.report(QUOTA_API, code, ok)


async def fetch(client, md5: str, dest: Path, router=None, max_wait: float = 120.0) -> str:
    """Download the file with this md5 into dest. Returns 'found' (bytes hash to md5), 'absent' (every mirror
    answered and none had it) or 'trouble' (blocked, rate-limited or down: try again another day). Every request
    first takes a slot from the router's md5_mirror budget; when that is spent, QuotaPaused is raised.
    Bytes land in '<dest>.part' and move into dest only after the md5 check, never over an existing file."""
    from mouseion import pdf_manager as P
    md5 = md5.lower()
    if dest.exists() and dest.stat().st_size >= 1024:
        return "absent"
    final, dest = dest, dest.with_name(dest.name + ".part")
    trouble = False
    for tpl in mirrors():
        url = tpl.format(md5=md5)
        host = _host(url)
        if _blocked.get(host, 0) >= BLOCKS_BEFORE_SKIP:
            trouble = True
            continue
        await _polite(router, max_wait)
        try:
            r = await client.get(url, timeout=20.0)
        except Exception as e:  # noqa: BLE001 - a dead mirror is normal; try the next one
            logger.debug("md5 mirror %s failed: %s", url, e)
            _report(router, host, None, False)
            trouble = True
            continue
        if r.status_code == 404:
            _report(router, host, 404, True)          # answered: it does not have this file
            continue
        if r.status_code != 200:
            _report(router, host, r.status_code, False)
            trouble = True
            continue
        _report(router, host, 200, True)
        html = "html" in r.headers.get("content-type", "").lower()
        links = download_links(r.text, str(r.url)) if html else [url]
        for link in links[:DOWNLOADS_PER_PAGE]:
            await _polite(router, max_wait)
            try:
                ok = await P._stream_download(client, link, dest, follow_html_links=False)
            except Exception as e:  # noqa: BLE001 - blocked/rate-limited link: try the next one
                logger.debug("md5 download %s failed: %s", link, e)
                _report(router, _host(link), 429 if "rate" in str(e).lower() else None, False)
                trouble = True
                ok = False
            if ok:
                if _md5_file(dest) == md5:
                    os.replace(dest, final)
                    _report(router, _host(link), 200, True)
                    return "found"
                dest.unlink(missing_ok=True)       # our own .part download, never a library file
    return "trouble" if trouble else "absent"


async def fetch_md5(client, md5: str, dest: Path, router=None) -> bool:
    """True only when a file with this md5 was downloaded into dest (see fetch)."""
    return await fetch(client, md5, dest, router) == "found"


async def lookup(client, ref, dest: Path) -> dict | None:
    """pdf_manager strategy: the first catalog candidate whose md5-verified file downloads; its row, or None.
    Uses the same md5_mirror budget as the sweep; a spent budget is a temporary failure, not a miss."""
    from mouseion.api_router import get_router
    from mouseion.pdf_manager import TemporaryDownloadError
    router = get_router()
    for c in candidates(ref):
        try:
            if await fetch(client, c["md5"], dest, router, max_wait=5.0) == "found":
                return c
        except QuotaPaused as e:
            raise TemporaryDownloadError(str(e)) from e
    return None


def _targets(db, limit: int | None) -> list:
    from mouseion.db import _row_to_ref
    with db._db() as conn:
        rows = conn.execute(
            "SELECT * FROM refs WHERE (pdf_local IS NULL OR pdf_local = '') AND (pdf_drive_id IS NULL OR pdf_drive_id = '') "
            "AND (pdf_path IS NULL OR pdf_path = '') AND ((isbn IS NOT NULL AND isbn != '') OR (doi IS NOT NULL AND doi != '') "
            "OR (title IS NOT NULL AND length(title) > 12)) ORDER BY (isbn IS NULL OR isbn = '') LIMIT ?",
            (limit or -1,)).fetchall()
    out = []
    for row in rows:
        ref = _row_to_ref(row)
        ref._db_id = row["id"]
        out.append(ref)
    return out


def quota(router=None) -> dict:
    from mouseion.api_router import _DEFAULT_LIMITS, get_router
    st = (router or get_router()).status().get(QUOTA_API) or {}
    return {"used_today": st.get("day_count", 0), "per_day": st.get("per_day") or _DEFAULT_LIMITS[QUOTA_API].per_day,
            "cooling_s": st.get("cooldown_s", 0)}


async def sweep(limit: int | None = None, dry_run: bool = False, progress=print, state: dict | None = None,
                stop=None, wait_for_quota: bool = False) -> dict:
    """Try the catalog for every reference still without a PDF; files go where pdf_manager puts PDFs.

    Network use is capped by the router's md5_mirror budget (per minute, per day, minimum spacing, backoff on
    403/429). When the day's budget is spent the sweep pauses: it returns ('paused') or, with wait_for_quota,
    waits for the next day and continues. `state` (a dict) is updated live for the app; `stop` (a
    threading.Event) ends the sweep between references. Only a reference whose candidates every mirror answered
    for is recorded as a miss; blocked or rate-limited ones stay eligible."""
    import asyncio

    import httpx

    from mouseion import annas_catalog as A
    from mouseion.api_router import get_router
    from mouseion.db import RefDatabase
    from mouseion.pdf_manager import _tally_bump, get_pdf_dir, sanitize_filename
    state = state if state is not None else {}
    con = A.open_catalog()
    if con is None:
        state.update(status="no_catalog")
        return {"status": "no_catalog", "hint": "python -m mouseion.annas_catalog build"}
    router = get_router()
    tot = {"checked": 0, "skipped_tried": 0, "with_candidates": 0, "found": 0, "missed": 0, "retry_later": 0}
    state.update(status="running", **tot, quota=quota(router), found_items=state.get("found_items", []))
    with RefDatabase() as db:
        refs = _targets(db, limit)
    state["total"] = len(refs)
    pdf_dir = get_pdf_dir()
    status = "done"
    try:
        async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
            i = 0
            t0 = last_beat = time.time()
            while i < len(refs):
                if stop is not None and stop.is_set():
                    status = "stopped"
                    break
                if time.time() - last_beat >= HEARTBEAT_S:     # a log line per minute, found or not
                    last_beat = time.time()
                    done = tot["checked"] + tot["skipped_tried"]
                    rate = done / max(1.0, last_beat - t0)
                    progress(json.dumps({"progress": f"{done}/{len(refs)}", **tot, "refs_per_min": round(rate * 60, 1),
                                         "eta_h": round((len(refs) - done) / rate / 3600, 1) if rate else None,
                                         "quota": quota(router), "status": state.get("status")}))
                ref = refs[i]
                rid, eh = ref._db_id, router.entry_hash(ref)
                if router.was_tried(rid, LEDGER, eh):
                    tot["skipped_tried"] += 1
                    i += 1
                    continue
                cands = candidates(ref, con)
                if not cands:
                    tot["checked"] += 1
                    if not dry_run:
                        router.record_attempt(rid, LEDGER, eh, "miss")
                    i += 1
                    state.update(tot)
                    continue
                if dry_run:
                    tot["checked"] += 1
                    tot["with_candidates"] += 1
                    i += 1
                    continue
                name = sanitize_filename(ref)
                dest = pdf_dir / name
                outcomes, hit = [], None
                try:
                    for c in cands:
                        o = await fetch(client, c["md5"], dest, router)
                        outcomes.append(o)
                        if o == "found":
                            hit = c
                            break
                except QuotaPaused:
                    state.update(tot, quota=quota(router))
                    if not wait_for_quota:
                        status = "paused"
                        break
                    state["status"] = "waiting for tomorrow's budget"
                    while not router.can_call(QUOTA_API):
                        if stop is not None and stop.is_set():
                            break
                        await asyncio.sleep(60)
                    state["status"] = "running"
                    continue                                   # same reference again, with fresh budget
                tot["checked"] += 1
                tot["with_candidates"] += 1
                _tally_bump(SOURCE, "tried")
                if hit:
                    _tally_bump(SOURCE, "found")
                    with RefDatabase() as db:
                        db.update_integration_ids(rid, pdf_local=str(dest), pdf_path=name)
                    router.record_attempt(rid, LEDGER, eh, "hit")
                    tot["found"] += 1
                    item = {"ref": rid, "title": (ref.title or "")[:120], "md5": hit["md5"], "match": hit["match"],
                            "file": name}
                    state["found_items"] = (state.get("found_items", []) + [item])[-20:]
                    progress(json.dumps(item, ensure_ascii=False))
                elif "trouble" in outcomes:
                    tot["retry_later"] += 1                    # not a miss: a mirror could not be asked
                else:
                    router.record_attempt(rid, LEDGER, eh, "miss")
                    tot["missed"] += 1
                i += 1
                state.update(tot, quota=quota(router))
    finally:
        con.close()
        router.flush()
    state.update(tot, status=status, quota=quota(router))
    return {"status": status, **tot, "quota": quota(router)}


def _lower_priority() -> None:
    try:
        import psutil
        proc = psutil.Process()
        proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
    except Exception as e:  # noqa: BLE001 - best effort; the sweep still runs at normal priority
        logger.debug("could not lower the sweep's priority: %s", e)


def main(argv=None) -> int:
    import argparse
    import asyncio
    ap = argparse.ArgumentParser(prog="mouseion.annas_fetch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sweep")
    s.add_argument("--limit", type=int)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--wait", action="store_true", help="when the daily budget is spent, wait for tomorrow and go on")
    t = sub.add_parser("try")
    t.add_argument("ref_id")
    a = ap.parse_args(argv)
    if a.cmd == "sweep":
        _lower_priority()                    # catalog matching is CPU work; never compete with Bruno's own apps
        res = asyncio.run(sweep(a.limit, a.dry_run, progress=lambda line: print(line, flush=True),
                                wait_for_quota=a.wait))
    else:
        from mouseion.db import RefDatabase
        with RefDatabase() as db:
            ref = db.get(a.ref_id)
        res = {"candidates": candidates(ref) if ref else [], "found": ref is not None}
    print(json.dumps(res, indent=1, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
