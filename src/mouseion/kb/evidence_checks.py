"""Post-publication checks on library papers, from Evidence Guide (evidence.guide, Robyn Dawes Institute).

Evidence Guide is an open registry of checks on published papers: citation audits (e.g. a paper that substantively
cites a retracted work), statistical recalculations, image checks, computational reruns. Its public read API needs
no key (https://api.evidence.guide/checks/v1/public). This module:

  scan     counts approved checks for every library DOI, 50 per request (the API's batch limit), and stores the
           counts in kb.db (evidence_checks); polite: one request per second, honours Retry-After on 429
  records  fetches the records for one DOI and keeps what a reader needs: source, assertion kind, the cited
           work(s), licence and credit (the API asks callers to preserve attribution, licence and modification notice)

A zero count means no approved public record, NOT that the paper passed a check (the API says so explicitly).

    python -m mouseion.kb.evidence_checks scan [--limit N]
    python -m mouseion.kb.evidence_checks show <doi>
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from typing import Callable, Iterable, Optional

BASE = "https://api.evidence.guide/checks/v1/public"
BATCH = 50
SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence_checks (
    doi TEXT PRIMARY KEY, ref_id TEXT, approved_count INTEGER, checked_at TEXT DEFAULT (datetime('now')));
CREATE INDEX IF NOT EXISTS idx_evchk_count ON evidence_checks (approved_count);
"""


def ensure(kb: sqlite3.Connection) -> None:
    kb.executescript(SCHEMA)


def _norm(doi: str) -> str:
    d = (doi or "").strip().lower()
    for p in ("https://doi.org/", "http://doi.org/", "doi:"):
        if d.startswith(p):
            d = d[len(p):]
    return d


def _get(path: str, params, http=None, tries: int = 3) -> dict:
    """GET with Retry-After handling. `http` is a callable(url, params) -> (status, headers, json) for tests."""
    if http is None:
        import httpx

        def http(url, p):
            r = httpx.get(url, params=p, timeout=30, headers={"Accept": "application/json"})
            return r.status_code, r.headers, (r.json() if r.status_code == 200 else None)
    for _ in range(tries):
        status, headers, data = http(BASE + path, params)
        if status == 200:
            return data
        if status == 429:
            time.sleep(min(60, float((headers or {}).get("Retry-After") or 5)))
            continue
        raise RuntimeError(f"evidence.guide {path}: HTTP {status}")
    raise RuntimeError(f"evidence.guide {path}: still rate-limited")


def counts(dois: Iterable[str], http=None, pause: float = 1.0) -> dict:
    """doi -> approved_count (None when the API calls the identifier invalid)."""
    dois = [d for d in dict.fromkeys(_norm(x) for x in dois) if d]
    out = {}
    for i in range(0, len(dois), BATCH):
        chunk = dois[i:i + BATCH]
        data = _get("/identifier-counts", [("id", f"doi:{d}") for d in chunk], http)
        for d, r in zip(chunk, data.get("results") or []):
            out[d] = r.get("approved_count") if r.get("status") == "ok" else None
        if pause and i + BATCH < len(dois):
            time.sleep(pause)
    return out


def records(doi: str, limit: int = 20, http=None) -> list[dict]:
    """The approved check records for one DOI, reduced to what a reader needs, with attribution kept."""
    data = _get("/identifier-checks", {"scheme": "doi", "value": _norm(doi), "limit": limit}, http)
    out = []
    for it in data.get("items") or []:
        f = it.get("fields") or {}
        a = f.get("source_assertion") or {}
        src = (f.get("source_attribution") or [{}])[0]
        out.append({
            "publication_id": it.get("publication_id"),
            "source": src.get("source_name") or a.get("source_name"),
            "assertion": a.get("assertion_kind"),
            "cited_works": [w.get("value") for w in a.get("cited_work_identifiers") or []],
            "counts": {k: a[k] for k in ("support_count", "mentioned_in_passing_count") if k in a},
            "licence": src.get("license_uri"),
            "credit": src.get("credit_text"),
            "modification_notice": src.get("modification_notice"),
            "url": f"https://evidence.guide/publications/{it.get('publication_id')}",
        })
    return out


def scan(lib, kb, limit: Optional[int] = None, http=None, pause: float = 1.0,
         progress: Optional[Callable] = None) -> dict:
    """Count approved checks for every library DOI and store them; returns totals and the flagged refs."""
    ensure(kb)
    rows = lib.execute("SELECT id, doi FROM refs WHERE doi IS NOT NULL AND doi != ''").fetchall()
    pairs = [(r[0], _norm(r[1])) for r in rows][: limit or None]
    by_doi = {d: rid for rid, d in pairs}
    got = counts(by_doi, http=http, pause=pause)
    kb.executemany("INSERT OR REPLACE INTO evidence_checks (doi, ref_id, approved_count, checked_at) "
                   "VALUES (?, ?, ?, datetime('now'))", [(d, by_doi[d], n) for d, n in got.items()])
    kb.commit()
    flagged = sorted(((n, d) for d, n in got.items() if n), reverse=True)
    if progress:
        progress(len(got), len(pairs))
    return {"checked": len(got), "with_checks": len(flagged),
            "flagged": [{"doi": d, "ref_id": by_doi[d], "approved_count": n} for n, d in flagged[:50]]}


def flagged(kb, n: int = 50) -> list[dict]:
    ensure(kb)
    return [{"doi": d, "ref_id": r, "approved_count": c, "checked_at": t} for d, r, c, t in kb.execute(
        "SELECT doi, ref_id, approved_count, checked_at FROM evidence_checks WHERE approved_count > 0 "
        "ORDER BY approved_count DESC LIMIT ?", (n,))]


def main(argv=None) -> int:
    import argparse

    from mouseion.kb.store import open_kb, open_library
    ap = argparse.ArgumentParser(prog="mouseion.kb.evidence_checks")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--limit", type=int)
    sub.add_parser("show").add_argument("doi")
    sub.add_parser("flagged")
    a = ap.parse_args(argv)
    if a.cmd == "show":
        out = records(a.doi)
    else:
        lib, kb = open_library(), open_kb()
        out = scan(lib, kb, a.limit) if a.cmd == "scan" else flagged(kb)
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
