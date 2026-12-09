"""Find PDFs the other sources missed, through Mouseion's own Anna's Archive catalog (mouseion.annas_catalog).

Anna's live search answers scripts with DDoS-Guard 403s (2026-12-07), so the old website strategy never finds
anything. The catalog already knows, offline, which files exist and their md5. This module:

  candidates  matches a reference to catalog rows: DOI/ISBN through the identifier index (exact), otherwise a
              title full-text search accepted only on a close title match plus the first author's surname
  fetch_md5   downloads a file by md5 from md5-addressed mirror pages (MOUSEION_MD5_MIRRORS, '{md5}' placeholders)
              and keeps it ONLY if the downloaded bytes hash to that md5, so a wrong file can never be filed
  lookup      the pdf_manager strategy (one reference)
  sweep       the backlog: every library reference still without a PDF, including books with only an ISBN or a
              title that the DOI-based sweeps never try. Own attempt ledger ("annas_catalog_v1").

    python -m mouseion.annas_fetch sweep [--limit N] [--dry-run]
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
            res = A.search(title, n=20, ext="pdf", con=con)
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


def download_links(html: str, base: str) -> list[str]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        href, text = a["href"], a.get_text(" ", strip=True)
        if _LINK_HREF.search(href) or _LINK_TEXT.search(text):
            u = urljoin(base, href)
            if u.startswith("http") and u not in out:
                out.append(u)
    return out


async def fetch_md5(client, md5: str, dest: Path) -> bool:
    """Download the file with this md5 into dest; True only when the saved bytes hash to md5. Bytes land in
    '<dest>.part' first and are moved into dest only after the md5 check, and never over an existing file."""
    from mouseion import pdf_manager as P
    md5 = md5.lower()
    if dest.exists() and dest.stat().st_size >= 1024:
        return False
    final, dest = dest, dest.with_name(dest.name + ".part")
    for tpl in mirrors():
        url = tpl.format(md5=md5)
        try:
            r = await client.get(url, timeout=20.0)
        except Exception as e:  # noqa: BLE001 - a dead mirror is normal; try the next one
            logger.debug("md5 mirror %s failed: %s", url, e)
            continue
        if r.status_code != 200:
            continue
        links = [url] if "html" not in r.headers.get("content-type", "").lower() else download_links(r.text, str(r.url))
        for link in links[:4]:
            try:
                ok = await P._stream_download(client, link, dest, follow_html_links=False)
            except Exception as e:  # noqa: BLE001 - blocked/rate-limited link: try the next one
                logger.debug("md5 download %s failed: %s", link, e)
                ok = False
            if ok:
                if _md5_file(dest) == md5:
                    os.replace(dest, final)
                    return True
                dest.unlink(missing_ok=True)       # our own .part download, never a library file
    return False


async def lookup(client, ref, dest: Path) -> dict | None:
    """pdf_manager strategy: the first catalog candidate whose md5-verified file downloads; its row, or None."""
    for c in candidates(ref):
        if await fetch_md5(client, c["md5"], dest):
            return c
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


async def sweep(limit: int | None = None, dry_run: bool = False, progress=print) -> dict:
    """Try the catalog for every reference still without a PDF; files go where pdf_manager puts PDFs."""
    import httpx

    from mouseion import annas_catalog as A
    from mouseion.api_router import get_router
    from mouseion.db import RefDatabase
    from mouseion.pdf_manager import _tally_bump, get_pdf_dir, sanitize_filename
    con = A.open_catalog()
    if con is None:
        return {"status": "no_catalog", "hint": "python -m mouseion.annas_catalog build"}
    router = get_router()
    tot = {"checked": 0, "skipped_tried": 0, "with_candidates": 0, "found": 0, "missed": 0}
    with RefDatabase() as db:
        refs = _targets(db, limit)
    pdf_dir = get_pdf_dir()
    async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for ref in refs:
            rid, eh = ref._db_id, router.entry_hash(ref)
            if router.was_tried(rid, LEDGER, eh):
                tot["skipped_tried"] += 1
                continue
            tot["checked"] += 1
            cands = candidates(ref, con)
            if not cands:
                if not dry_run:
                    router.record_attempt(rid, LEDGER, eh, "miss")
                continue
            tot["with_candidates"] += 1
            if dry_run:
                continue
            name = sanitize_filename(ref)
            dest = pdf_dir / name
            hit = None
            _tally_bump(SOURCE, "tried")
            for c in cands:
                if await fetch_md5(client, c["md5"], dest):
                    hit = c
                    break
            if hit:
                _tally_bump(SOURCE, "found")
                with RefDatabase() as db:
                    db.update_integration_ids(rid, pdf_local=str(dest), pdf_path=name)
                router.record_attempt(rid, LEDGER, eh, "hit")
                tot["found"] += 1
                progress(json.dumps({"ref": rid, "md5": hit["md5"], "match": hit["match"], "file": name}))
            else:
                router.record_attempt(rid, LEDGER, eh, "miss")
                tot["missed"] += 1
    con.close()
    return {"status": "ok", **tot}


def main(argv=None) -> int:
    import argparse
    import asyncio
    ap = argparse.ArgumentParser(prog="mouseion.annas_fetch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sweep")
    s.add_argument("--limit", type=int)
    s.add_argument("--dry-run", action="store_true")
    t = sub.add_parser("try")
    t.add_argument("ref_id")
    a = ap.parse_args(argv)
    if a.cmd == "sweep":
        res = asyncio.run(sweep(a.limit, a.dry_run))
    else:
        from mouseion.db import RefDatabase
        with RefDatabase() as db:
            ref = db.get(a.ref_id)
        res = {"candidates": candidates(ref) if ref else [], "found": ref is not None}
    print(json.dumps(res, indent=1, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
