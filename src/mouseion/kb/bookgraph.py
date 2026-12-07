"""BookGraph: which books and authors a book (or essay) cites in its running text, resolved and drawn as a graph.

The idea follows ThiagoLira's BookGraph (citation network of the books an author mentions, laid out on a timeline);
that repository has no licence, so this is an independent implementation on Mouseion's own pieces:

  text     the full-text chunks already in kb.db (built by `python -m mouseion.kb build-fulltext`)
  extract  1. patterns (always, free): author-year citations "(Whitehead 1929)", "Kant's Critique of Pure Reason",
              quoted titles with an author nearby ("... Borges, in "The Library of Babel", ...")
           2. optional local LLM (Ollama, the model Mouseion already uses; --llm): a JSON list of {title, author}
              per chunk, for mentions without typographic cues
  resolve  the library (refs FTS + fuzzy title match), then the Anna's Archive catalog (mouseion.annas_catalog);
           unresolved mentions are kept by name
  graph    nodes = the source books and what they cite; edges weighted by mention count, each with its contexts;
           `export_html` draws a self-contained timeline (x = year) in one file

    python -m mouseion.kb.bookgraph scan <ref_id> [--llm] [--max-chunks N]
    python -m mouseion.kb.bookgraph show <ref_id>             # what it cites
    python -m mouseion.kb.bookgraph cited-by "Whitehead"      # which library books cite an author or title
    python -m mouseion.kb.bookgraph export graph.html [ref_id ...]
"""
from __future__ import annotations

import html
import json
import re
import sqlite3
import sys
from difflib import SequenceMatcher
from typing import Callable, Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS book_mentions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_ref TEXT NOT NULL, chunk_id INTEGER, page INTEGER,
    title TEXT, author TEXT, year INTEGER, context TEXT, how TEXT,   -- how: pattern | llm
    target_kind TEXT, target_id TEXT,                                  -- library | annas | NULL (unresolved)
    target_title TEXT, target_author TEXT, target_year INTEGER, score REAL);
CREATE INDEX IF NOT EXISTS idx_bm_src ON book_mentions (src_ref);
CREATE INDEX IF NOT EXISTS idx_bm_target ON book_mentions (target_kind, target_id);
CREATE TABLE IF NOT EXISTS book_scans (
    src_ref TEXT PRIMARY KEY, chunks INTEGER, mentions INTEGER, method TEXT,
    scanned_at TEXT DEFAULT (datetime('now')));
"""


def ensure(kb: sqlite3.Connection) -> None:
    kb.executescript(SCHEMA)


# --------------------------------------------------------------------------- extraction (patterns)

_NAME = r"[A-Z][a-zà-ÿ'’\-]+(?:\s(?:de|da|do|dos|van|von|der|la|le|du|di)?\s?[A-Z][a-zà-ÿ'’\-]+)?"
_TITLE_WORD = r"(?:[A-Z0-9][\w'’\-:,]*|of|the|a|an|and|in|on|to|for|de|da|do|e|o|a|la|le|der|die|das|und|zur|zum)"
# (Whitehead 1929) / (Whitehead and Russell, 1910) / (Kant 1781/1787)
AUTHOR_YEAR = re.compile(rf"\(({_NAME})(?:\s(?:and|&|e)\s({_NAME}))?(?:\set\sal\.)?,?\s(1[5-9]\d\d|20[0-2]\d)[a-z]?(?:/\d{{4}})?"
                         r"(?:[,:]\s?(?:p{1,2}\.\s?)?\d+(?:[-–]\d+)?)?\)")
# Kant's Critique of Pure Reason / Hegel’s Phenomenology of Spirit
POSSESSIVE = re.compile(rf"\b({_NAME})['’]s\s((?:{_TITLE_WORD}\s){{1,9}}{_TITLE_WORD})")
# Borges, in "The Library of Babel" / Borges's “Funes the Memorious”
QUOTED = re.compile(rf"\b({_NAME})(?:['’]s|,?\s(?:in|em|en|dans)|,)?\s[\"“«]([^\"”»]{{4,120}})[\"”»]")

_STOP_AUTHORS = {"The", "This", "That", "These", "In", "On", "It", "He", "She", "We", "They", "But", "And", "For",
                 "See", "Cf", "Chapter", "Section", "Part", "Book", "Volume", "Figure", "Table", "January",
                 "February", "March", "April", "May", "June", "July", "August", "September", "October",
                 "November", "December", "God", "Ibid", "Op"}
_STOP_TITLE_HEADS = {"of", "the", "a", "an", "and", "in", "on", "to", "for"}


def _clean_title(t: str) -> str:
    t = re.sub(r"\s+", " ", t).strip(" ,.;:")
    words = t.split()
    while words and words[-1].lower() in _STOP_TITLE_HEADS:   # "Critique of Pure Reason and" -> drop the tail
        words.pop()
    return " ".join(words)


def _window(text: str, a: int, b: int, w: int = 160) -> str:
    return re.sub(r"\s+", " ", text[max(0, a - w): min(len(text), b + w)]).strip()


def extract_patterns(text: str) -> list[dict]:
    """Mentions with typographic cues. Deterministic, no model."""
    out, seen = [], set()

    def add(author, title, year, a, b):
        author = (author or "").strip()
        if author.split(" ")[0] in _STOP_AUTHORS:
            return
        title = _clean_title(title or "")
        if title and len(title) < 4:
            return
        key = (author.lower(), title.lower(), year)
        if key in seen:
            return
        seen.add(key)
        out.append({"author": author, "title": title, "year": year, "context": _window(text, a, b), "how": "pattern"})

    for m in AUTHOR_YEAR.finditer(text):
        who = m.group(1) + (f" and {m.group(2)}" if m.group(2) else "")
        add(who, "", int(m.group(3)), m.start(), m.end())
    for m in POSSESSIVE.finditer(text):
        title = m.group(2)
        if len(title.split()) >= 2:      # "Kant's view" is not a title; two title-case words at least
            add(m.group(1), title, None, m.start(), m.end())
    for m in QUOTED.finditer(text):
        add(m.group(1), m.group(2), None, m.start(), m.end())
    return out


# --------------------------------------------------------------------------- extraction (local LLM, optional)

_LLM_PROMPT = ("List every book, essay or other written work that this passage cites or names, with its author. "
               'Reply with JSON only: {"works": [{"title": "...", "author": "..."}]}. Use "" for an unknown field. '
               "Do not list people who are only mentioned without a work, and do not invent works.")


def llm_extractor(url: Optional[str] = None, model: Optional[str] = None, timeout: float = 120.0) -> Callable:
    """A chunk -> mentions function calling Ollama's /api/chat in JSON mode (the same local model Mouseion's
    citation parser falls back to). Returns [] on any failure: the pattern pass still stands."""
    import httpx

    from mouseion import llm as L

    url = url or L.OLLAMA_URL
    model = model or L.OLLAMA_MODEL

    def run(text: str) -> list[dict]:
        try:
            r = httpx.post(f"{url}/api/chat", timeout=timeout, json={
                "model": model, "stream": False, "format": "json",
                "messages": [{"role": "system", "content": _LLM_PROMPT}, {"role": "user", "content": text[:3500]}],
                "options": {"temperature": 0.0, "num_predict": 600, "num_ctx": 2048}})
            r.raise_for_status()
            data = json.loads(((r.json().get("message") or {}).get("content")) or "{}")
        except Exception:
            return []
        works = data.get("works") if isinstance(data, dict) else data
        out = []
        for w in works or []:
            if not isinstance(w, dict):
                continue
            title, author = str(w.get("title") or "").strip(), str(w.get("author") or "").strip()
            if len(title) >= 4 and title.lower() in text.lower():      # grounded: the title must be in the passage
                i = text.lower().find(title.lower())
                out.append({"author": author, "title": title, "year": None, "how": "llm",
                            "context": _window(text, i, i + len(title))})
        return out

    return run


# --------------------------------------------------------------------------- resolution

def _sim(a: str, b: str) -> float:
    a, b = (a or "").lower(), (b or "").lower()
    if not a or not b:
        return 0.0
    full = SequenceMatcher(None, a, b).ratio()
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    part = 1.0 if short in long_ and len(short) >= 8 else 0.0      # "Principia Mathematica" in "... Vol. 1"
    return max(full, 0.92 * part)


def _authors_text(raw) -> str:
    try:
        au = json.loads(raw or "[]")
        return " ".join((a.get("family") or a.get("name") or "") for a in au if isinstance(a, dict))
    except Exception:
        return str(raw or "")


def resolve(mention: dict, lib: Optional[sqlite3.Connection], catalog=None, min_score: float = 0.82) -> dict:
    """Best match in the library, then in the Anna's catalog. Author-year mentions (no title) resolve only in
    the library, by author surname and year."""
    title, author, year = mention.get("title") or "", mention.get("author") or "", mention.get("year")
    surname = author.split(" and ")[0].split()[-1] if author else ""
    if lib is not None:
        try:
            if title:
                from mouseion.kb import search as S
                rows = S.search_refs(lib, f"{title} {surname}".strip(), 5)
                ids = [r.get("ref_id") or r.get("id") for r in rows]
            else:
                ids = [r[0] for r in lib.execute(
                    "SELECT id FROM refs WHERE year = ? AND authors LIKE ? LIMIT 5", (year, f"%{surname}%"))]
            for rid in ids:
                r = lib.execute("SELECT id, title, authors, year FROM refs WHERE id = ?", (rid,)).fetchone()
                if not r:
                    continue
                r_title, r_auth = r[1] or "", _authors_text(r[2])
                score = _sim(title, r_title) if title else (1.0 if surname.lower() in r_auth.lower() else 0.0)
                if surname and surname.lower() not in r_auth.lower():
                    score *= 0.8
                if score >= min_score:
                    return {"target_kind": "library", "target_id": r[0], "target_title": r_title,
                            "target_author": r_auth, "target_year": r[3], "score": round(score, 3)}
        except Exception:
            pass
    if title and catalog is not None:
        try:
            from mouseion import annas_catalog as A
            res = A.search(f"{title} {surname}".strip(), 5, con=catalog)
            best = None
            for b in res.get("results", []):
                score = _sim(title, b.get("title", ""))
                if surname and surname.lower() not in (b.get("author") or "").lower():
                    score *= 0.8
                if score >= min_score and (best is None or score > best[0]):
                    best = (score, b)
            if best:
                b = best[1]
                return {"target_kind": "annas", "target_id": b["md5"], "target_title": b.get("title"),
                        "target_author": b.get("author"), "target_year": b.get("year"), "score": round(best[0], 3)}
        except Exception:
            pass
    return {"target_kind": None, "target_id": None, "target_title": None, "target_author": None,
            "target_year": None, "score": None}


# --------------------------------------------------------------------------- scan

def scan(lib, kb, ref_id: str, extractors: Iterable[Callable] = (extract_patterns,), catalog=None,
         max_chunks: Optional[int] = None, method: str = "pattern") -> dict:
    """Extract and resolve the mentions in one library document's full text; replaces its earlier scan."""
    ensure(kb)
    rows = kb.execute("SELECT id, page, text FROM chunks WHERE ref_id = ? ORDER BY ord", (ref_id,)).fetchall()
    if max_chunks:
        rows = rows[:max_chunks]
    if not rows:
        return {"ref_id": ref_id, "status": "no_fulltext"}
    kb.execute("DELETE FROM book_mentions WHERE src_ref = ?", (ref_id,))
    n = 0
    cache: dict = {}
    for cid, page, text in rows:
        found, keys = [], set()
        for ex in extractors:
            for m in ex(text):
                k = ((m.get("author") or "").lower(), (m.get("title") or "").lower(), m.get("year"))
                if k not in keys:
                    keys.add(k)
                    found.append(m)
        for m in found:
            k = ((m.get("author") or "").lower(), (m.get("title") or "").lower(), m.get("year"))
            if k not in cache:
                cache[k] = resolve(m, lib, catalog)
            t = cache[k]
            if t.get("target_kind") == "library" and t.get("target_id") == ref_id:
                continue                                  # a book naming itself is not a citation
            kb.execute("INSERT INTO book_mentions (src_ref, chunk_id, page, title, author, year, context, how, "
                       "target_kind, target_id, target_title, target_author, target_year, score) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (ref_id, cid, page, m.get("title"), m.get("author"), m.get("year"), m.get("context"),
                        m.get("how"), t["target_kind"], t["target_id"], t["target_title"], t["target_author"],
                        t["target_year"], t["score"]))
            n += 1
    kb.execute("INSERT OR REPLACE INTO book_scans (src_ref, chunks, mentions, method) VALUES (?,?,?,?)",
               (ref_id, len(rows), n, method))
    kb.commit()
    resolved = kb.execute("SELECT count(*) FROM book_mentions WHERE src_ref = ? AND target_kind IS NOT NULL",
                          (ref_id,)).fetchone()[0]
    return {"ref_id": ref_id, "status": "ok", "chunks": len(rows), "mentions": n, "resolved": resolved}


# --------------------------------------------------------------------------- queries

def _node_key(r) -> tuple:
    kind, tid, title, author = r["target_kind"], r["target_id"], r["title"], r["author"]
    if kind:
        return (f"{kind}:{tid}", r["target_title"] or title, r["target_author"] or author, r["target_year"])
    label = title or author
    return (f"name:{(author or '').lower()}|{(title or '').lower()}", label, author, r["year"])


def cites(kb, ref_id: str, n: int = 50) -> list[dict]:
    """What one document cites, grouped by target, most-mentioned first, with up to three contexts each."""
    ensure(kb)
    prev, kb.row_factory = kb.row_factory, sqlite3.Row
    groups: dict = {}
    for r in kb.execute("SELECT * FROM book_mentions WHERE src_ref = ? ORDER BY id", (ref_id,)):
        key, label, author, year = _node_key(r)
        g = groups.setdefault(key, {"id": key, "title": label, "author": author, "year": year, "mentions": 0,
                                    "pages": [], "contexts": [], "resolved": bool(r["target_kind"])})
        g["mentions"] += 1
        if r["page"] and r["page"] not in g["pages"]:
            g["pages"].append(r["page"])
        if len(g["contexts"]) < 3:
            g["contexts"].append(r["context"])
    kb.row_factory = prev
    return sorted(groups.values(), key=lambda g: -g["mentions"])[:n]


def cited_by(kb, query: str, n: int = 50) -> list[dict]:
    """Which scanned documents mention an author or a title (substring, case-insensitive)."""
    ensure(kb)
    q = f"%{query.lower()}%"
    rows = kb.execute(
        "SELECT src_ref, count(*), group_concat(DISTINCT coalesce(target_title, title)) FROM book_mentions "
        "WHERE lower(coalesce(author,'')) LIKE ? OR lower(coalesce(title,'')) LIKE ? "
        "OR lower(coalesce(target_author,'')) LIKE ? OR lower(coalesce(target_title,'')) LIKE ? "
        "GROUP BY src_ref ORDER BY 2 DESC LIMIT ?", (q, q, q, q, n)).fetchall()
    return [{"ref_id": r[0], "mentions": r[1], "works": [w for w in (r[2] or "").split(",") if w][:10]} for r in rows]


def graph(lib, kb, src_refs: Optional[list[str]] = None) -> dict:
    """Nodes and weighted edges for the scanned documents (all of them by default)."""
    ensure(kb)
    if not src_refs:
        src_refs = [r[0] for r in kb.execute("SELECT src_ref FROM book_scans")]
    nodes: dict = {}
    edges: dict = {}
    for sref in src_refs:
        meta = None
        if lib is not None:
            meta = lib.execute("SELECT title, authors, year FROM refs WHERE id = ?", (sref,)).fetchone()
        sid = f"library:{sref}"
        nodes[sid] = {"id": sid, "title": (meta[0] if meta else sref), "author": _authors_text(meta[1]) if meta else "",
                      "year": meta[2] if meta else None, "source": True}
        for c in cites(kb, sref, 10_000):
            nodes.setdefault(c["id"], {"id": c["id"], "title": c["title"], "author": c["author"], "year": c["year"],
                                       "source": False})
            e = edges.setdefault((sid, c["id"]), {"source": sid, "target": c["id"], "weight": 0, "contexts": []})
            e["weight"] += c["mentions"]
            e["contexts"] = (e["contexts"] + c["contexts"])[:3]
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


# --------------------------------------------------------------------------- HTML timeline

_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>BookGraph</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#fbfaf7;--fg:#1d1b16;--mut:#77705f;--src:#9c3d1e;--node:#2f5d62;--edge:rgba(47,93,98,.22)}
@media (prefers-color-scheme:dark){:root{--bg:#16150f;--fg:#ece7da;--mut:#a39c89;--src:#e0875f;--node:#7fb4b9;--edge:rgba(127,180,185,.25)}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.4 Georgia,serif}
header{padding:16px 20px}h1{margin:0;font-size:20px}p{margin:4px 0;color:var(--mut)}
#wrap{overflow:auto;padding:0 20px 20px}svg text{fill:var(--fg);font:11px Georgia,serif}
.e{stroke:var(--edge)}.n{fill:var(--node)}.s{fill:var(--src)}.hl{stroke:var(--src);stroke-opacity:.9}
#tip{position:fixed;max-width:420px;background:var(--bg);border:1px solid var(--mut);padding:8px 10px;display:none;font-size:12px}
</style></head><body>
<header><h1>BookGraph</h1><p>__SUMMARY__</p><p>x = year; red = scanned book; line width = mentions. Hover a node.</p></header>
<div id="wrap"><svg id="g"></svg></div><div id="tip"></div>
<script>
const G=__DATA__;const svg=document.getElementById('g'),tip=document.getElementById('tip');
const ns='http://www.w3.org/2000/svg',years=G.nodes.map(n=>n.year).filter(y=>y);
const y0=Math.min(...years,1900)-10,y1=Math.max(...years,2000)+10,W=Math.max(900,(y1-y0)*6),rowH=16;
const und=G.nodes.filter(n=>!n.year);const pos={};let lanes={};
G.nodes.filter(n=>n.year).sort((a,b)=>a.year-b.year).forEach(n=>{const x=40+(n.year-y0)/(y1-y0)*(W-80);
 let l=0;while((lanes[l]||-1e9)>x-150)l++;lanes[l]=x;pos[n.id]=[x,110+l*rowH];});
const topY=110+Object.keys(lanes).length*rowH+30;und.forEach((n,i)=>{pos[n.id]=[40+(i%6)*((W-80)/6),topY+Math.floor(i/6)*rowH];});
const H=topY+Math.ceil(und.length/6)*rowH+40;svg.setAttribute('width',W);svg.setAttribute('height',H);
function el(t,a){const e=document.createElementNS(ns,t);for(const k in a)e.setAttribute(k,a[k]);svg.appendChild(e);return e}
for(let y=Math.ceil(y0/50)*50;y<=y1;y+=50){const x=40+(y-y0)/(y1-y0)*(W-80);el('line',{x1:x,x2:x,y1:20,y2:H,stroke:'var(--edge)'});const t=el('text',{x:x+2,y:14});t.textContent=y}
if(und.length){const t=el('text',{x:40,y:topY-10});t.textContent='year unknown'}
const lines=G.edges.map(e=>{const a=pos[e.source],b=pos[e.target];if(!a||!b)return null;
 const mx=(a[0]+b[0])/2,my=Math.min(a[1],b[1])-Math.min(90,12+Math.abs(a[0]-b[0])/6);
 return [e,el('path',{d:`M${a[0]},${a[1]} Q${mx},${my} ${b[0]},${b[1]}`,fill:'none',class:'e','stroke-width':Math.min(6,1+Math.log2(e.weight))})]}).filter(Boolean);
G.nodes.forEach(n=>{const [x,y]=pos[n.id];const c=el('circle',{cx:x,cy:y,r:n.source?6:4,class:n.source?'s':'n'});
 const t=el('text',{x:x+7,y:y+4});t.textContent=((n.author||'').split(/[ ,]/).pop()||'')+(n.title?' · '+n.title.slice(0,40):'');
 c.onmouseenter=ev=>{lines.forEach(([e,l])=>l.classList.toggle('hl',e.source===n.id||e.target===n.id));
  const ctx=G.edges.filter(e=>e.target===n.id||e.source===n.id).flatMap(e=>e.contexts).slice(0,3);
  tip.innerHTML='<b>'+esc(n.title||'')+'</b><br>'+esc(n.author||'')+(n.year?' ('+n.year+')':'')+ctx.map(c=>'<p>… '+esc(c)+' …</p>').join('');
  tip.style.display='block';tip.style.left=Math.min(ev.clientX+12,innerWidth-440)+'px';tip.style.top=(ev.clientY+12)+'px'};
 c.onmouseleave=()=>{tip.style.display='none';lines.forEach(([e,l])=>l.classList.remove('hl'))}});
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
</script></body></html>"""


def export_html(g: dict, path: str) -> dict:
    src = sum(1 for n in g["nodes"] if n.get("source"))
    summary = (f"{src} scanned book(s), {len(g['nodes']) - src} cited works and authors, "
               f"{sum(e['weight'] for e in g['edges'])} mentions")
    doc = _HTML.replace("__SUMMARY__", html.escape(summary)).replace(
        "__DATA__", json.dumps(g, ensure_ascii=False).replace("</", "<\\/"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(doc)
    return {"path": path, "nodes": len(g["nodes"]), "edges": len(g["edges"])}


# --------------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    import argparse

    from mouseion.kb.store import open_kb, open_library

    ap = argparse.ArgumentParser(prog="mouseion.kb.bookgraph")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("ref_ids", nargs="+")
    s.add_argument("--llm", action="store_true", help="also ask the local Ollama model (slower, finds more)")
    s.add_argument("--max-chunks", type=int)
    sub.add_parser("show").add_argument("ref_id")
    sub.add_parser("cited-by").add_argument("query")
    e = sub.add_parser("export")
    e.add_argument("path")
    e.add_argument("ref_ids", nargs="*")
    for p in sub.choices.values():
        p.add_argument("--library")
        p.add_argument("--kb")
    a = ap.parse_args(argv)
    lib, kb = open_library(a.library), open_kb(a.kb)
    if a.cmd == "scan":
        from mouseion import annas_catalog as A
        cat = A.open_catalog()
        ex = [extract_patterns] + ([llm_extractor()] if a.llm else [])
        out = [scan(lib, kb, r, ex, cat, a.max_chunks, "pattern+llm" if a.llm else "pattern") for r in a.ref_ids]
    elif a.cmd == "show":
        out = cites(kb, a.ref_id)
    elif a.cmd == "cited-by":
        out = cited_by(kb, a.query)
    else:
        out = export_html(graph(lib, kb, a.ref_ids or None), a.path)
    print(json.dumps(out, indent=1, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
