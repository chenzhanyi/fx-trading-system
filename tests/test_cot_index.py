from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from fx.data import cot_index


def _receipt(raw: bytes, received: datetime):
    return (json.dumps({"source_url": cot_index.INDEX_URL,
        "final_url": cot_index.INDEX_URL, "sha256": cot_index._sha(raw),
        "bytes": len(raw), "retrieved_at_utc": received.isoformat().replace("+00:00", "Z")},
        sort_keys=True, separators=(",", ":")) + "\n").encode()


def test_verify_current_index_proof_rehashes_bytes_and_bounds_capture_time():
    raw = (b'<a href="cot123113.html">12/31/2013</a>'
           b'<a href="/MarketReports/CommitmentsofTraders/HistoricalViewable/cot110326.htm">'
           b'Nov 3, 2026</a><a href="https://www.cftc.gov/MarketReports/CommitmentsofTraders/'
           b'HistoricalViewable/cot110326.htm">duplicate</a>')
    now = datetime(2026, 11, 20, 4, 0, tzinfo=timezone.utc)
    receipt = _receipt(raw, now)
    proof = cot_index.verify_current_index_proof(raw, receipt,
        not_before_utc=now - timedelta(minutes=1), not_after_utc=now)
    assert proof["observed_through_report_date"] == "2026-11-03"
    assert proof["report_dates"] == ["2013-12-31", "2026-11-03"]
    assert proof["index_sha256"] == cot_index._sha(raw)
    assert proof["receipt_sha256"] == cot_index._sha(receipt)
    with pytest.raises(ValueError, match="SHA/size"):
        cot_index.verify_current_index_proof(raw + b"x", receipt,
            not_before_utc=now - timedelta(minutes=1), not_after_utc=now)
    with pytest.raises(ValueError, match="preflight window"):
        cot_index.verify_current_index_proof(raw, receipt,
            not_before_utc=now + timedelta(seconds=1), not_after_utc=now + timedelta(minutes=1))


def test_capture_current_index_atomically_archives_exact_response(tmp_path, monkeypatch):
    raw = b'<a href="/MarketReports/CommitmentsofTraders/HistoricalViewable/cot110326.htm">x</a>'

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def read(self):
            return raw
        def geturl(self):
            return cot_index.INDEX_URL

    monkeypatch.setattr(cot_index, "urlopen", lambda *_args, **_kwargs: Response())
    captured = cot_index.capture_current_index(tmp_path,
        not_before_utc=datetime.now(timezone.utc) - timedelta(minutes=1))
    assert captured["index_sha256"] == cot_index._sha(raw)
    assert open(captured["html_path"], "rb").read() == raw
    receipt_bytes = open(captured["receipt_path"], "rb").read()
    assert cot_index._sha(receipt_bytes) == captured["receipt_sha256"]


def test_capture_current_reports_preserves_all_official_moving_sources(tmp_path, monkeypatch):
    from fx.data import cot_live

    requested = []

    class Response:
        def __init__(self, url, body):
            self.url = url
            self.body = body
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def read(self):
            return self.body
        def geturl(self):
            return self.url

    def fake_open(request, timeout=20):
        requested.append(request.full_url)
        return Response(request.full_url, heading_for(request.full_url).encode())

    def fake_parse(raw, receipt, report_type, series):
        return {"report_date": receipt["report_date_in_request"],
                "updated_local_date": "2026-11-10",
                "retrieved_at_utc": receipt["retrieved_at_utc"],
                "official_public_bound_utc": "2026-11-12T05:00:00Z",
                "records": [{"market_code": "088691", "open_interest": 5,
                             "categories": {"managed_money": {"long": 3, "short": 2, "spread": 0}},
                             "raw_row_sha256": "a" * 64}]}

    def heading_for(url):
        if "/dea/options/" in url:
            series = "Futures and Options Combined" if url.rsplit("/", 1)[-1].startswith("deacme") else "Options and Futures Combined"
        else:
            series = "Futures Only"
        name = url.rsplit("/", 1)[-1]
        if name.startswith(("deacme", "deacmx")):
            return f"Commitments of Traders - {series}, November 10, 2026"
        if name.startswith("financial_"):
            return f"Traders in Financial Futures - {series} Positions as of November 10, 2026"
        return f"Disaggregated Commitments of Traders - {series}, November 10, 2026"

    monkeypatch.setattr(cot_index, "urlopen", fake_open)
    monkeypatch.setattr(cot_live, "parse_official_release", fake_parse)
    lower = datetime.now(timezone.utc) - timedelta(minutes=1)
    captured = cot_index.capture_current_reports(tmp_path, not_before_utc=lower)
    assert len(captured["reports"]) == 8
    assert len(captured["artifacts"]) == 8
    assert any(url.endswith("/dea/options/deacmxlof.htm") for url in requested)
    assert any(url.endswith("/dea/futures/other_lf.htm") for url in requested)
    assert all((tmp_path / item["html_path"]).is_file()
               and (tmp_path / item["receipt_path"]).is_file()
               for item in captured["artifacts"])
    assert captured["reports"][0]["records"][0]["market_code"] == "088691"
    assert cot_index.verify_current_reports_proof(captured, tmp_path,
        not_before_utc=lower, not_after_utc=datetime.now(timezone.utc) + timedelta(minutes=1)) == captured
    tampered = json.loads(json.dumps(captured))
    tampered["reports"][0]["records"][0]["raw_row_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="canonical reparse"):
        cot_index.verify_current_reports_proof(tampered, tmp_path,
            not_before_utc=lower, not_after_utc=datetime.now(timezone.utc) + timedelta(minutes=1))
