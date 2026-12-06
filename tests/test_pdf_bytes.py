"""An HTML page served as application/pdf (or from a .pdf URL) must never be saved as a paper."""
import asyncio

import httpx

from mouseion import pdf_fetch
from mouseion.pdf_bytes import looks_like_pdf

HTML = b"<!DOCTYPE html><html><head><title>Access denied</title></head><body>" + b"x" * 1000 + b"</body></html>"
PDF = b"%PDF-1.7\n" + b"0" * 5000


def test_looks_like_pdf():
    assert looks_like_pdf(PDF)
    assert looks_like_pdf(b"\r\n" + PDF)
    assert not looks_like_pdf(HTML)
    assert not looks_like_pdf(b"")


def _run(body, tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_fetch, "_make_filename", lambda ref: "paper")
    transport = httpx.MockTransport(lambda req: httpx.Response(200, headers={"content-type": "application/pdf"}, content=body))

    async def go():
        async with httpx.AsyncClient(transport=transport) as client:
            return await pdf_fetch._download(client, "https://example.org/x.pdf", tmp_path, ref=None)
    return asyncio.run(go())


def test_html_labelled_pdf_is_rejected(tmp_path, monkeypatch):
    assert _run(HTML, tmp_path, monkeypatch) is None
    assert not list(tmp_path.iterdir())


def test_real_pdf_is_kept(tmp_path, monkeypatch):
    p = _run(PDF, tmp_path, monkeypatch)
    assert p is not None and p.read_bytes().startswith(b"%PDF")
