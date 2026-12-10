"""Anna's Archive book catalog: search the archive's books from Mouseion, offline.

Anna's Archive's live search sits behind DDoS-Guard (scripted requests get 403, checked 2026-12-07), so Mouseion keeps
its own index built from the metadata tables the archive publishes for mirrors (torrent
`aa_derived_mirror_metadata_20260208`, the `allthethings.<table>.NNNNN.dat.gz` CSV dumps). Only metadata is fetched:
title, author, publisher, year, language, format, size, ISBN/DOI and the file's md5. No book is downloaded here.

    python -m mouseion.annas_catalog fetch            # aria2c: the selected tables' .dat.gz into the raw dir
    python -m mouseion.annas_catalog build            # stream them into annas_catalog.db (FTS5)
    python -m mouseion.annas_catalog search "principia mathematica"
    python -m mouseion.annas_catalog stats

Tables are read by their CSV header names, never by column position. Searching needs only the .db.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, Iterator, Optional

DEFAULT_DIR = Path(os.environ.get("MOUSEION_ANNAS_DIR") or Path.home() / ".local" / "share" / "mouseion" / "annas")
TORRENT_NAME = "aa_derived_mirror_metadata_20260208"
# Where the .torrent comes from (Anna's own torrent pages are behind DDoS-Guard). Pinned by sha256.
TORRENT_URL = ("https://codeload.github.com/ThiagoLira/AnnaArchiveAgent/zip/refs/heads/main",
               f"AnnaArchiveAgent-main/{TORRENT_NAME}.torrent")
TORRENT_SHA256 = os.environ.get("MOUSEION_ANNAS_TORRENT_SHA256", "")
MIN_FREE_GB = float(os.environ.get("MOUSEION_ANNAS_MIN_FREE_GB", "12"))

# table -> source label and field map {catalog field: [header names, first non-empty wins]}
TABLES = {
    "libgenrs_updated": ("libgen_rs", {
        "md5": ["MD5"], "title": ["Title"], "author": ["Author"], "publisher": ["Publisher"], "year": ["Year"],
        "lang": ["Language"], "ext": ["Extension"], "size": ["Filesize"], "isbn": ["Identifier", "IdentifierWODash"],
        "doi": ["Doi"], "series": ["Series"]}),
    "libgenrs_fiction": ("libgen_rs_fiction", {
        "md5": ["MD5"], "title": ["Title"], "author": ["Author"], "publisher": ["Publisher"], "year": ["Year"],
        "lang": ["Language"], "ext": ["Extension"], "size": ["Filesize"], "isbn": ["Identifier"],
        "series": ["Series"]}),
    "zlib_book": ("zlib", {
        "md5": ["md5_reported", "md5"], "title": ["title"], "author": ["author"], "publisher": ["publisher"],
        "year": ["year"], "lang": ["language"], "ext": ["extension"], "size": ["filesize_reported", "filesize"],
        "series": ["series"]}),
}
FIELDS = ("md5", "title", "author", "publisher", "year", "lang", "ext", "size", "isbn", "doi", "series")

SCHEMA = """
CREATE TABLE IF NOT EXISTS books(
    rowid INTEGER PRIMARY KEY, md5 TEXT NOT NULL UNIQUE, title TEXT, author TEXT, publisher TEXT, year INTEGER,
    lang TEXT, ext TEXT, size INTEGER, isbn TEXT, doi TEXT, series TEXT, sources TEXT);
CREATE TABLE IF NOT EXISTS ids(code TEXT NOT NULL, book INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS books_fts USING fts5(
    title, author, publisher, series, content='books', content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2');
"""


def catalog_path() -> Path:
    return Path(os.environ.get("MOUSEION_ANNAS_CATALOG") or DEFAULT_DIR / "annas_catalog.db")


def open_catalog(path: Optional[Path] = None, write: bool = False) -> Optional[sqlite3.Connection]:
    p = Path(path or catalog_path())
    if not write and not p.exists():
        return None
    if write:
        p.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(p)
        con.executescript(SCHEMA)
        return con
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True)


# --------------------------------------------------------------------------- identifiers

def _isbn13(raw: str) -> Optional[str]:
    s = re.sub(r"[^0-9Xx]", "", raw or "").upper()
    if len(s) == 13 and s.isdigit():
        return s
    if len(s) == 10 and s[:9].isdigit():
        core = "978" + s[:9]
        check = (10 - sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(core)) % 10) % 10
        return core + str(check)
    return None


def isbns(raw: str) -> list[str]:
    out = []
    for part in re.split(r"[,;\s]+", raw or ""):
        i = _isbn13(part)
        if i and i not in out:
            out.append(i)
    return out


_DOI = re.compile(r"\b10\.\d{4,9}/\S+", re.I)


def doi_of(raw: str) -> Optional[str]:
    m = _DOI.search(raw or "")
    return m.group(0).rstrip(".,;").lower() if m else None


# --------------------------------------------------------------------------- ingest

def _val(v: str) -> str:
    v = (v or "").strip()
    return "" if v in ("\\N", "NULL") else v


def schema_columns(sql: str) -> list[str]:
    """Column names, in order, from a CREATE TABLE dump (the table's -schema.sql.gz)."""
    return re.findall(r"^\s+`(\w+)`", sql, re.M)


def rows_from_dat(lines: Iterable[str], table: str, columns: Optional[list[str]] = None) -> Iterator[dict]:
    """CSV (mydumper .dat). The first line is taken as the header when it names the md5 column; otherwise the
    columns come from the table's schema (`columns`) and the first line is data. Skips rows without a valid md5."""
    source, fmap = TABLES[table]
    reader = csv.reader(lines)
    first = next(reader, None)
    if not first:
        return
    md5_names = {n.lower() for n in fmap["md5"]}
    has_header = any(h.strip().strip("`").lower() in md5_names for h in first)
    if has_header:
        header, pending = first, []
    elif columns:
        header, pending = columns, [first]
    else:
        raise ValueError(f"{table}: no header line and no schema columns")
    pos = {h.strip().strip("`").lower(): i for i, h in enumerate(header)}
    cols = {f: [pos[n.lower()] for n in names if n.lower() in pos] for f, names in fmap.items()}
    if not cols.get("md5"):
        raise ValueError(f"{table}: no md5 column in header {header[:12]}")
    import itertools
    for row in itertools.chain(pending, reader):
        rec = {"source": source}
        for f, idx in cols.items():
            rec[f] = next((v for v in (_val(row[i]) for i in idx if i < len(row)) if v), "")
        md5 = rec["md5"].lower()
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            continue
        rec["md5"] = md5
        m = re.search(r"\d{4}", rec.get("year") or "")
        rec["year"] = int(m.group(0)) if m else None
        rec["size"] = int(rec["size"]) if (rec.get("size") or "").isdigit() else None
        rec["ext"] = (rec.get("ext") or "").lower()[:8]
        rec["isbn"] = " ".join(isbns(rec.get("isbn") or ""))
        rec["doi"] = doi_of(rec.get("doi") or "") or ""
        yield rec


def ingest(con: sqlite3.Connection, rows: Iterable[dict], batch: int = 50_000) -> int:
    """Upsert by md5 (a file in several collections keeps one row; its sources accumulate). Returns rows read."""
    n = 0
    buf: list[dict] = []

    def flush():
        con.executemany(
            "INSERT INTO books(md5,title,author,publisher,year,lang,ext,size,isbn,doi,series,sources) "
            "VALUES(:md5,:title,:author,:publisher,:year,:lang,:ext,:size,:isbn,:doi,:series,:source) "
            "ON CONFLICT(md5) DO UPDATE SET "
            "sources = CASE WHEN instr(','||books.sources||',', ','||excluded.sources||',') THEN books.sources "
            "ELSE books.sources||','||excluded.sources END, "
            "title = coalesce(nullif(books.title,''), excluded.title), "
            "author = coalesce(nullif(books.author,''), excluded.author), "
            "isbn = trim(books.isbn||' '||excluded.isbn), doi = coalesce(nullif(books.doi,''), excluded.doi)",
            [{f: r.get(f) for f in (*FIELDS, "source")} for r in buf])
        con.commit()
        buf.clear()

    for r in rows:
        buf.append(r)
        n += 1
        if len(buf) >= batch:
            flush()
    if buf:
        flush()
    return n


def finalize(con: sqlite3.Connection) -> dict:
    """(Re)build the full-text index and the identifier index once all tables are in."""
    con.execute("INSERT INTO books_fts(books_fts) VALUES('rebuild')")
    con.execute("DELETE FROM ids")
    last, step = 0, 200_000     # in rowid windows: the 8 GB PC must not hold millions of rows at once
    top = con.execute("SELECT coalesce(max(rowid), 0) FROM books").fetchone()[0]
    while last < top:
        chunk = con.execute("SELECT rowid, isbn, doi FROM books WHERE rowid > ? AND rowid <= ? "
                            "AND (isbn != '' OR doi != '')", (last, last + step)).fetchall()
        con.executemany("INSERT INTO ids(code, book) VALUES(?, ?)",
                        [(c, rowid) for rowid, isbn, doi in chunk
                         for c in dict.fromkeys([*(isbn or "").split(), *([doi] if doi else [])])])
        last += step
    con.execute("CREATE INDEX IF NOT EXISTS ids_code ON ids(code)")
    n = con.execute("SELECT count(*) FROM books").fetchone()[0]
    con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('built', ?), ('books', ?)",
                (time.strftime("%Y-%m-%d %H:%M"), str(n)))
    con.commit()
    return {"books": n}


# --------------------------------------------------------------------------- search

def _fts_query(q: str) -> str:
    toks = re.findall(r"\w+", q, re.UNICODE)
    return " ".join(f'"{t}"' for t in toks[:12])


def mirror_base() -> str:
    raw = os.environ.get("MOUSEION_ANNAS_MIRRORS", "https://annas-archive.gl")
    return raw.split(",")[0].strip().rstrip("/")


def _out(row: sqlite3.Row) -> dict:
    d = dict(row)
    size = d.pop("size", None)
    d["size_mb"] = round(size / 1e6, 1) if size else None
    d["url"] = f"{mirror_base()}/md5/{d['md5']}"
    return {k: v for k, v in d.items() if v not in ("", None)}


def search(query: str, n: int = 10, ext: Optional[str] = None, lang: Optional[str] = None,
           year_from: Optional[int] = None, year_to: Optional[int] = None,
           con: Optional[sqlite3.Connection] = None, fts: Optional[str] = None) -> dict:
    """ISBN / DOI / md5 go to the identifier index; anything else is a full-text search over title, author,
    publisher and series (title weighted highest). `fts` is a ready FTS5 expression (column filters allowed) used
    instead of the query text: callers that know the author use it to keep the match set small."""
    own = con is None
    con = con or open_catalog()
    if con is None:
        return {"status": "no_catalog", "catalog": str(catalog_path()),
                "hint": "build it on the PC: python -m mouseion.annas_catalog fetch && "
                        "python -m mouseion.annas_catalog build"}
    con.row_factory = sqlite3.Row
    cols = "b.md5, b.title, b.author, b.publisher, b.year, b.lang, b.ext, b.size, b.isbn, b.doi, b.series, b.sources"
    where, args = [], []
    if ext:
        where.append("b.ext = ?")
        args.append(ext.lower())
    if lang:
        where.append("lower(b.lang) LIKE ?")
        args.append(lang.lower() + "%")
    if year_from:
        where.append("b.year >= ?")
        args.append(int(year_from))
    if year_to:
        where.append("b.year <= ?")
        args.append(int(year_to))
    extra = (" AND " + " AND ".join(where)) if where else ""
    q = (query or "").strip()
    try:
        if re.fullmatch(r"[0-9a-fA-F]{32}", q):
            rows = con.execute(f"SELECT {cols} FROM books b WHERE b.md5 = ?{extra}", [q.lower(), *args]).fetchall()
            how = "md5"
        elif isbns(q) or doi_of(q):
            codes = isbns(q) or [doi_of(q)]
            ph = ",".join("?" * len(codes))
            rows = con.execute(f"SELECT DISTINCT {cols} FROM ids i JOIN books b ON b.rowid = i.book "
                               f"WHERE i.code IN ({ph}){extra} LIMIT ?", [*codes, *args, n]).fetchall()
            how = "identifier"
        else:
            fq = fts or _fts_query(q)
            if not fq:
                return {"status": "empty_query"}
            rows = con.execute(
                f"SELECT {cols} FROM books_fts f JOIN books b ON b.rowid = f.rowid WHERE books_fts MATCH ?{extra} "
                f"ORDER BY bm25(books_fts, 10.0, 4.0, 1.0, 1.0) LIMIT ?", [fq, *args, n]).fetchall()
            how = "fulltext"
        return {"status": "ok", "match": how, "results": [_out(r) for r in rows]}
    finally:
        if own:
            con.close()


def stats(con: Optional[sqlite3.Connection] = None) -> dict:
    own = con is None
    con = con or open_catalog()
    if con is None:
        return {"status": "no_catalog", "catalog": str(catalog_path())}
    try:
        meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        by = {}
        for (s,) in con.execute("SELECT sources FROM books"):
            for x in (s or "").split(","):
                by[x] = by.get(x, 0) + 1
        return {"status": "ok", "catalog": str(catalog_path()), **meta, "by_source": by}
    finally:
        if own:
            con.close()


# --------------------------------------------------------------------------- fetch (PC side)

def _bdecode(b: bytes, i: int = 0):
    c = b[i:i + 1]
    if c == b"i":
        j = b.index(b"e", i)
        return int(b[i + 1:j]), j + 1
    if c in (b"l", b"d"):
        i += 1
        out: list = []
        while b[i:i + 1] != b"e":
            v, i = _bdecode(b, i)
            out.append(v)
        return (out if c == b"l" else dict(zip(out[::2], out[1::2]))), i + 1
    j = b.index(b":", i)
    n = int(b[i:j])
    return b[j + 1:j + 1 + n], j + 1 + n


def torrent_files(torrent: Path) -> list[tuple[int, str, int]]:
    """(1-based index, path, size) for every file in the torrent: aria2c --select-file takes these indices."""
    t, _ = _bdecode(torrent.read_bytes())
    return [(k, "/".join(p.decode() for p in f[b"path"]), f[b"length"])
            for k, f in enumerate(t[b"info"][b"files"], 1)]


def wanted(files, tables=tuple(TABLES)) -> list[tuple[int, str, int]]:
    pat = re.compile(r"^mariadb/allthethings\.(%s)(\.\d+\.dat|-schema\.sql)\.gz$" % "|".join(map(re.escape, tables)))
    return [f for f in files if pat.match(f[1])]


def get_torrent(raw_dir: Path) -> Path:
    t = raw_dir / f"{TORRENT_NAME}.torrent"
    if not t.exists():
        import zipfile
        import httpx
        url, member = TORRENT_URL
        r = httpx.get(url, follow_redirects=True, timeout=120)
        r.raise_for_status()
        data = zipfile.ZipFile(io.BytesIO(r.content)).read(member)
        if TORRENT_SHA256:
            import hashlib
            if hashlib.sha256(data).hexdigest() != TORRENT_SHA256:
                raise SystemExit("torrent sha256 mismatch; not using it")
        raw_dir.mkdir(parents=True, exist_ok=True)
        t.write_bytes(data)
    return t


def fetch(raw_dir: Path = DEFAULT_DIR / "raw", aria2c: Optional[str] = None, timeout_s: int = 6 * 3600) -> dict:
    """Download only the selected tables. Refuses to start without MIN_FREE_GB + their size free on the drive."""
    torrent = get_torrent(raw_dir)
    sel = wanted(torrent_files(torrent))
    need = sum(s for _, _, s in sel) / 1e9
    free = shutil.disk_usage(raw_dir).free / 1e9
    if free < MIN_FREE_GB + need:
        return {"status": "low_disk", "free_gb": round(free, 1), "need_gb": round(MIN_FREE_GB + need, 1)}
    exe = aria2c or shutil.which("aria2c") or str(Path(os.environ.get("LOCALAPPDATA", "")) / "Egon" / "bin" / "aria2c.exe")
    p = subprocess.run([exe, f"--dir={raw_dir}", "--seed-time=0", "--file-allocation=none", "--bt-stop-timeout=1800",
                        "--console-log-level=warn", "--summary-interval=60",
                        "--select-file=" + ",".join(str(k) for k, _, _ in sel), str(torrent)],
                       capture_output=True, text=True, timeout=timeout_s)
    got = [(path, (raw_dir / TORRENT_NAME / path).exists()) for _, path, _ in sel]
    return {"status": "ok" if all(ok for _, ok in got) else "incomplete", "rc": p.returncode,
            "files": got, "tail": (p.stdout + p.stderr)[-400:]}


def build(raw_dir: Path = DEFAULT_DIR / "raw", path: Optional[Path] = None) -> dict:
    """Stream every downloaded table into a fresh catalog next to the live one, then swap it in."""
    live = Path(path or catalog_path())
    tmp = live.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    con = open_catalog(tmp, write=True)
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    report = {}
    for table in TABLES:
        mdir = raw_dir / TORRENT_NAME / "mariadb"
        parts = sorted(mdir.glob(f"allthethings.{table}.*.dat.gz"))
        schema = mdir / f"allthethings.{table}-schema.sql.gz"
        columns = (schema_columns(gzip.open(schema, "rt", encoding="utf-8", errors="replace").read())
                   if schema.exists() else None)
        n = 0
        for part in parts:
            with gzip.open(part, "rt", encoding="utf-8", errors="replace", newline="") as fh:
                n += ingest(con, rows_from_dat(fh, table, columns))
        report[table] = {"parts": len(parts), "rows": n}
    report.update(finalize(con))
    con.close()
    if report["books"]:
        os.replace(tmp, live)
    return report


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="mouseion.annas_catalog")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch")
    b = sub.add_parser("build")
    b.add_argument("--raw", help="raw dir (default: the Mouseion data dir), e.g. its Drive copy under G:")
    sub.add_parser("stats")
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("-n", type=int, default=10)
    s.add_argument("--ext")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        res = fetch()
    elif a.cmd == "build":
        res = build(Path(a.raw)) if a.raw else build()
    elif a.cmd == "stats":
        res = stats()
    else:
        res = search(a.query, a.n, a.ext)
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
