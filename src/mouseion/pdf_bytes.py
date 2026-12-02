"""One rule for every PDF writer: the BYTES decide, not the Content-Type header or the URL suffix.

2026-12-01: 537 files in the Mouseion PDF folder were ~1 KB HTML pages (paywall / error / redirect
pages served with a PDF content type or from a .pdf URL). They passed the old checks (header OR
suffix, and >= 1024 bytes) and were counted as downloaded papers.
"""

MIN_PDF_BYTES = 2048


def looks_like_pdf(head: bytes) -> bool:
    """True when the first bytes carry the PDF header (some servers prepend a little junk)."""
    return b"%PDF-" in (head or b"")[:1024]
