"""Find "PDFs" in the library that are really HTML/error pages, and (with --apply) quarantine them.

Nothing is deleted: each file is MOVED to <its folder>/.not_pdf_quarantine/, its ref's pdf_local/pdf_path
are cleared so the PDF finders try it again, and every change goes to an undo log (JSON) that
`--undo LOG` replays backwards. Only files under --max-bytes are opened (stat() does not hydrate
Drive placeholders; reading 1 KB of a small file does).

    python scripts/quarantine_fake_pdfs.py                 # dry run: counts + sample
    python scripts/quarantine_fake_pdfs.py --apply
    python scripts/quarantine_fake_pdfs.py --undo state/not_pdf_quarantine-<ts>.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from mouseion.pdf_bytes import looks_like_pdf  # noqa: E402

DB = Path.home() / ".local" / "share" / "mouseion" / "refs.db"


def scan(con, max_bytes):
    rows = con.execute("SELECT id, pdf_local, pdf_path FROM refs WHERE COALESCE(pdf_local,'')<>'' OR COALESCE(pdf_path,'')<>''").fetchall()
    bad, seen = [], set()
    for rid, local, path in rows:
        for p in {local, path} - {None, ""}:
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_size >= max_bytes:
                continue
            with open(p, "rb") as fh:
                head = fh.read(1024)
            if not looks_like_pdf(head):
                bad.append({"id": rid, "file": p, "size": st.st_size, "pdf_local": local, "pdf_path": path})
                seen.add(p)
    return len(rows), bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo")
    ap.add_argument("--max-bytes", type=int, default=16384)
    ap.add_argument("--db", default=str(DB))
    a = ap.parse_args()
    con = sqlite3.connect(a.db, timeout=60)
    if a.undo:
        log = json.loads(Path(a.undo).read_text(encoding="utf-8"))
        for b in log:
            if Path(b["moved_to"]).exists() and not Path(b["file"]).exists():
                shutil.move(b["moved_to"], b["file"])
            con.execute("UPDATE refs SET pdf_local=?, pdf_path=? WHERE id=?", (b["pdf_local"], b["pdf_path"], b["id"]))
        con.commit()
        print(f"undone: {len(log)}")
        return
    t0 = time.time()
    n, bad = scan(con, a.max_bytes)
    print(f"refs with a PDF: {n}; not really PDF: {len(bad)} ({len({b['file'] for b in bad})} files); {time.time() - t0:.0f} s")
    for b in bad[:8]:
        print("  ", b["size"], Path(b["file"]).name[:80])
    if not a.apply or not bad:
        return
    log = []
    for b in bad:
        src = Path(b["file"])
        q = src.parent / ".not_pdf_quarantine"
        q.mkdir(exist_ok=True)
        dst = q / src.name
        if src.exists():
            shutil.move(str(src), str(dst))
        b["moved_to"] = str(dst)
        con.execute("UPDATE refs SET pdf_local=NULL, pdf_path=NULL WHERE id=?", (b["id"],))
        log.append(b)
    con.commit()
    out = Path(__file__).resolve().parent.parent / "state"
    out.mkdir(exist_ok=True)
    lp = out / f"not_pdf_quarantine-{int(time.time())}.json"
    lp.write_text(json.dumps(log, indent=1), encoding="utf-8")
    print(f"quarantined {len(log)}; undo log {lp}")


if __name__ == "__main__":
    main()
