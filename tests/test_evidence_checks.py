"""Evidence Guide post-publication checks: batched counts, attribution kept in records, library scan stored."""
import json

from mouseion.db import RefDatabase
from mouseion.kb import evidence_checks as EC
from mouseion.kb.store import open_kb, open_library
from mouseion.models import Reference

RECORD = {"publication_id": "p1", "fields": {
    "work_identifiers": [{"scheme": "doi", "value": "10.1/a"}],
    "source_attribution": [{"source_name": "SaneCite", "license_uri": "https://creativecommons.org/licenses/by/4.0/",
                            "credit_text": "SaneCite (sanecite.com)", "modification_notice": "normalized"}],
    "source_assertion": {"assertion_kind": "source_reported_substantive_support_to_retracted_work",
                         "support_count": 1, "mentioned_in_passing_count": 0,
                         "cited_work_identifiers": [{"scheme": "doi", "value": "10.9/retracted"}]}}}


def fake_http(calls, flagged=("10.1/a",)):
    def http(url, params):
        calls.append((url, params))
        if url.endswith("/identifier-counts"):
            res = [{"status": "ok", "approved_count": 2 if v.split(":", 1)[1] in flagged else 0} for _, v in params]
            return 200, {}, {"results": res}
        if url.endswith("/identifier-checks"):
            return 200, {}, {"items": [RECORD] if params["value"] in flagged else []}
        return 404, {}, None
    return http


def test_counts_batch_50_and_normalise():
    calls = []
    dois = [f"https://doi.org/10.5/{i}" for i in range(120)] + ["10.1/A", "doi:10.1/a"]
    got = EC.counts(dois, http=fake_http(calls), pause=0)
    assert len(calls) == 3 and all(len(p) <= 50 for _, p in calls)
    assert got["10.1/a"] == 2 and got["10.5/0"] == 0 and len(got) == 121


def test_records_keep_attribution():
    r = EC.records("10.1/A", http=fake_http([]))
    assert r[0]["source"] == "SaneCite" and r[0]["cited_works"] == ["10.9/retracted"]
    assert r[0]["licence"].endswith("/by/4.0/") and r[0]["credit"] and r[0]["modification_notice"]
    assert r[0]["url"].endswith("/p1")


def test_rate_limit_is_honoured(monkeypatch):
    seq = iter([(429, {"Retry-After": "0"}, None), (200, {}, {"results": [{"status": "ok", "approved_count": 1}]})])
    monkeypatch.setattr(EC.time, "sleep", lambda s: None)
    assert EC.counts(["10.1/a"], http=lambda u, p: next(seq), pause=0) == {"10.1/a": 1}


def test_scan_stores_and_lists_flagged(tmp_path):
    with RefDatabase(path=str(tmp_path / "refs.db")) as db:
        a = db.upsert(Reference(title="A", doi="10.1/a"))
        db.upsert(Reference(title="B", doi="10.2/b"))
        db.upsert(Reference(title="C"))
    lib, kb = open_library(str(tmp_path / "refs.db")), open_kb(str(tmp_path / "kb.db"))
    r = EC.scan(lib, kb, http=fake_http([]), pause=0)
    assert r["checked"] == 2 and r["with_checks"] == 1 and r["flagged"][0]["ref_id"] == a
    assert [x["doi"] for x in EC.flagged(kb)] == ["10.1/a"]


def test_mcp_tool_listed():
    from mouseion.kb import mcp_server as M
    assert "evidence_checks" in M.tools(None, None)
