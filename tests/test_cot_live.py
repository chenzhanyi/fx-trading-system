from __future__ import annotations

import hashlib
import json
from datetime import date

import pytest

from fx.data.cot import CotStore
from fx.data.cot_live import CotLiveStore, append_official_release
from scripts.cot_poll_live import (_archive_work_schedule, _dated_pages,
    _family_from_release, _report_body_date)


def test_live_poll_uses_official_index_dates_and_moving_page_body_date():
    index = (b'<a href="/MarketReports/CommitmentsofTraders/HistoricalViewable/cot110326">'
             b'11/03/2026</a><a href="/MarketReports/CommitmentsofTraders/HistoricalViewable/cot102726">'
             b'10/27/2026</a>')
    pages = _dated_pages(index, "https://www.cftc.gov/index.htm")
    assert [day for day, _url in pages] == ["2026-10-27", "2026-11-03"]
    current_page = b"Commitments of Traders - Futures Only, November 10, 2026\n"
    assert _report_body_date(current_page, "legacy") == "2026-11-10"


def test_recovery_schedule_tracks_each_cme_comex_page_independently():
    cme = ("legacy", "futures_only", "deacmelf")
    comex = ("legacy", "futures_only", "deacmxlf")
    schedule = _archive_work_schedule(
        ["2026-10-27", "2026-11-03"], (cme, comex),
        {cme: ["2026-10-27", "2026-11-03", "2026-11-10"],
         comex: ["2026-10-27"]}, 8)
    # CME's moving page advanced, but the separately failed COMEX 11/03
    # receipt is still selected for retry on the next invocation.
    assert comex in schedule["2026-11-03"]


def test_same_head_retries_missing_exchange_page_without_backdating_receipt(tmp_path):
    history_root = tmp_path / "history"
    history_root.mkdir()
    annual, release_proof = b"annual", b"official-history"
    (history_root / "annual.bin").write_bytes(annual)
    (history_root / "release.json").write_bytes(release_proof)
    annual_sha = hashlib.sha256(annual).hexdigest()
    proof_sha = hashlib.sha256(release_proof).hexdigest()
    row = {"market_code": "099741", "report_type": "legacy", "series": "futures_only",
        "report_date": "2023-11-03", "available_after_utc": None,
        "available_at_utc": "2023-11-08T20:30:00Z", "release_precision": "verified_instant",
        "categories": {"noncommercial": {"long": 100, "short": 80, "spread": 5}},
        "open_interest": 1000, "source_file": "annual.bin", "source_sha256": annual_sha,
        "release_evidence_file": "release.json", "release_evidence_sha256": proof_sha,
        "raw_row_sha256": "a" * 64, "version_sha256": "b" * 64}
    manifest = {"schema": "fx-cot-snapshot-v1", "requirements": {},
        "report_dates": {"legacy:futures_only": ["2023-11-03"]},
        "source_files": {"annual.bin": {"sha256": annual_sha},
                         "release.json": {"sha256": proof_sha}}, "observations": [row]}
    (history_root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    historical = CotStore(history_root)
    live_root = tmp_path / "live"
    calendar = ["2023-11-03", "2026-10-27", "2026-11-03", "2026-11-10"]

    def append(day, family, long_value, received):
        month = date.fromisoformat(day).strftime("%B %d, %Y")
        report = ("EURO FX - CHICAGO MERCANTILE EXCHANGE Code-099741\n"
            f"Commitments of Traders - Futures Only, {month}\n"
            f"All : 1000 {long_value} 80 5 300 250 0 550 100 90\nUpdated November 13, 2026\n").encode()
        receipt = {"final_url": f"https://www.cftc.gov/dea/futures/{family}.htm",
            "report_date_in_request": day, "retrieved_at_utc": received,
            "sha256": hashlib.sha256(report).hexdigest(), "bytes": len(report),
            "official_family": family, "official_report_dates": calendar}
        return append_official_release(live_root, historical, report,
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode(),
            "legacy", "futures_only")

    # First pass: moving CME page advanced, while the 11/03 COMEX page is a
    # temporary 404 and the last successful COMEX page is 10/27.
    append("2026-11-10", "deacmelf", 150, "2026-11-19T12:00:00Z")
    append("2026-10-27", "deacmxlf", 125, "2026-11-19T12:01:00Z")
    latest = {}
    for ref in CotLiveStore(historical, live_root, _build_index=False)._head["releases"]:
        family = _family_from_release(ref, live_root)
        key = (ref["report_type"], ref["series"], family)
        latest.setdefault(key, []).append(ref["report_date"])
    cme = ("legacy", "futures_only", "deacmelf")
    comex = ("legacy", "futures_only", "deacmxlf")
    schedule = _archive_work_schedule(calendar[1:], (cme, comex), latest, 8)
    assert comex in schedule["2026-11-03"]

    before = CotLiveStore(historical, live_root).as_of(
        "099741", "legacy", "noncommercial", "2026-11-19T12:02:00Z")
    assert before.report_date == "2026-11-10"
    assert before.previous_report_date == "2026-11-03"
    assert before.change_available is False
    # The second run recovers 11/03 in the same feed. Its actual receipt time,
    # not its historical report date, activates the previously missing delta.
    recovered = append("2026-11-03", "deacmxlf", 135, "2026-11-20T12:00:00Z")
    after = CotLiveStore(historical, live_root, index_sha256=recovered["head_sha256"]).as_of(
        "099741", "legacy", "noncommercial", "2026-11-20T12:00:01Z")
    assert after.report_date == "2026-11-10"
    assert after.previous_report_date == "2026-11-03"
    assert after.change_available is True
    assert after.previous_version_sha256
    assert after.source_sha256s


def test_live_cot_feed_is_forward_only_append_only_and_pinned(tmp_path):
    history_root = tmp_path / "history"
    history_root.mkdir()
    annual, receipt_file = b"annual-proof", b"historic-receipt"
    (history_root / "annual.bin").write_bytes(annual)
    (history_root / "historic-receipt.json").write_bytes(receipt_file)
    source_files = {
        "annual.bin": {"sha256": hashlib.sha256(annual).hexdigest()},
        "historic-receipt.json": {"sha256": hashlib.sha256(receipt_file).hexdigest()},
    }
    historical_row = {
        "market_code": "099741", "report_type": "legacy", "series": "futures_only",
        "report_date": "2023-11-03", "available_at_utc": "2023-11-08T20:30:00Z",
        "available_after_utc": None, "release_precision": "verified_instant",
        "categories": {"noncommercial": {"long": 100, "short": 80, "spread": 5}},
        "open_interest": 1000, "source_file": "annual.bin", "source_sha256": hashlib.sha256(annual).hexdigest(),
        "release_evidence_file": "historic-receipt.json", "release_evidence_sha256": hashlib.sha256(receipt_file).hexdigest(),
        "raw_row_sha256": "a" * 64, "version_sha256": "b" * 64,
    }
    manifest = {"schema": "fx-cot-snapshot-v1", "requirements": {},
                "report_dates": {"legacy:futures_only": ["2023-11-03"]},
                "source_files": source_files, "observations": [historical_row]}
    (history_root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    historical = CotStore(history_root)
    live_root = tmp_path / "live"
    pinned_empty = CotLiveStore(historical, live_root)

    def release(report_day, updated_day, retrieved_at, longs, calendar=None):
        month = date.fromisoformat(report_day).strftime("%B %d, %Y")
        updated = date.fromisoformat(updated_day).strftime("%B %d, %Y")
        report = ("EURO FX - CHICAGO MERCANTILE EXCHANGE Code-099741\n"
                  f"Commitments of Traders - Futures Only, {month}\n"
                  f"All : 1000 {longs} 80 5 300 250 0 550 100 90\nUpdated {updated}\n").encode()
        receipt = {"report_date_in_request": report_day, "final_url": "https://www.cftc.gov/reports/test.htm",
                   "retrieved_at_utc": retrieved_at, "sha256": hashlib.sha256(report).hexdigest(),
                   "bytes": len(report),
                   "official_report_dates": calendar or ["2023-11-03", "2023-11-07", "2023-11-14"]}
        raw_receipt = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
        return report, raw_receipt

    report1, receipt1 = release("2023-11-07", "2023-11-10", "2023-11-10T20:31:00Z", 120)
    appended1 = append_official_release(live_root, historical, report1, receipt1, "legacy", "futures_only")
    assert appended1["available_after_utc"] == "2023-11-10T20:31:00Z"
    assert not (live_root / "views").exists()
    live1 = CotLiveStore(historical, live_root, index_sha256=appended1["head_sha256"])
    assert live1.as_of("099741", "legacy", "noncommercial", "2023-11-10T20:31:00Z").report_date == "2023-11-03"
    obs1 = live1.as_of("099741", "legacy", "noncommercial", "2023-11-10T20:31:01Z")
    assert obs1.report_date == "2023-11-07"
    assert obs1.release_precision == "official_cftc_receipt_time"
    assert obs1.base_manifest_sha256 == historical.manifest_sha256
    assert obs1.live_manifest_sha256 == live1.live_manifest_sha256
    assert obs1.composite_manifest_sha256 == live1.composite_manifest_sha256
    assert obs1.live_release_receipt_sha256 == hashlib.sha256(receipt1).hexdigest()

    report2, receipt2 = release("2023-11-14", "2023-11-17", "2023-11-18T12:00:00Z", 130)
    appended2 = append_official_release(live_root, historical, report2, receipt2, "legacy", "futures_only")
    # This already-open view remains immutable when the active head advances.
    assert live1.as_of("099741", "legacy", "noncommercial", "2023-11-20T00:00:00Z").report_date == "2023-11-07"
    live2 = CotLiveStore(historical, live_root, index_sha256=appended2["head_sha256"])
    obs2 = live2.as_of("099741", "legacy", "noncommercial", "2023-11-18T12:00:01Z")
    assert obs2.report_date == "2023-11-14"
    assert obs2.previous_report_date == "2023-11-07"
    assert obs2.previous_version_sha256
    assert obs2.previous_raw_row_sha256
    reopened_old = CotLiveStore(historical, live_root, index_sha256=appended1["head_sha256"])
    assert reopened_old.live_manifest_sha256 == appended1["head_sha256"]
    assert reopened_old.as_of("099741", "legacy", "noncommercial",
                              "2023-11-20T00:00:00Z").report_date == "2023-11-07"
    with pytest.raises(ValueError, match="unknown or not an active-HEAD ancestor"):
        CotLiveStore(historical, live_root, index_sha256="f" * 64)
    assert not (live_root / "views").exists()
    repeated = append_official_release(live_root, historical, report1, receipt1, "legacy", "futures_only")
    assert repeated["idempotent"] is True
    assert repeated["head_sha256"] == live2.live_manifest_sha256

    report_correction, receipt_correction = release("2023-11-07", "2023-11-12", "2023-11-12T15:00:00Z", 125)
    with pytest.raises(ValueError, match="correction notice evidence"):
        append_official_release(live_root, historical, report_correction, receipt_correction,
                                "legacy", "futures_only")
    notice = b"Official CFTC correction: the November 7, 2023 report contained an error and is revised."
    notice_receipt = {"final_url": "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalSpecialAnnouncements/index.htm",
                      "sha256": hashlib.sha256(notice).hexdigest(), "bytes": len(notice),
                      "retrieved_at_utc": "2023-11-12T15:01:00Z"}
    notice_receipt_raw = json.dumps(notice_receipt, sort_keys=True, separators=(",", ":")).encode()
    revised = append_official_release(live_root, historical, report_correction, receipt_correction,
        "legacy", "futures_only", correction_html_bytes=notice,
        correction_receipt_bytes=notice_receipt_raw)
    assert revised["available_after_utc"] == "2023-11-12T15:01:00Z"
    live3 = CotLiveStore(historical, live_root, index_sha256=revised["head_sha256"])
    assert live3.as_of("099741", "legacy", "noncommercial", "2023-11-12T15:01:00Z").long == 120
    corrected = live3.as_of("099741", "legacy", "noncommercial", "2023-11-12T15:01:01Z")
    assert corrected.long == 125
    assert corrected.correction_evidence_sha256 == hashlib.sha256(notice).hexdigest()
    assert corrected.correction_receipt_sha256 == hashlib.sha256(notice_receipt_raw).hexdigest()

    # A three-year gap in live captures must not compare the new report to 2023.
    current_calendar = ["2023-11-03", "2023-11-07", "2023-11-14",
                        "2026-11-03", "2026-11-10"]
    report_current, receipt_current = release("2026-11-10", "2026-11-13",
        "2026-11-19T19:30:00Z", 150, calendar=current_calendar)
    appended_current = append_official_release(live_root, historical, report_current,
        receipt_current, "legacy", "futures_only")
    live_current = CotLiveStore(historical, live_root, index_sha256=appended_current["head_sha256"])
    current = live_current.as_of("099741", "legacy", "noncommercial", "2026-11-19T19:30:01Z")
    assert current.report_date == "2026-11-10"
    assert current.previous_report_date == "2026-11-03"
    assert current.change_available is False
    assert current.change_long is None


def test_poll_cli_refuses_persistent_mode_before_loading_cot_snapshot(monkeypatch, capsys):
    import sys
    from scripts import cot_poll_live

    monkeypatch.setattr(sys, "argv", ["cot_poll_live.py", "--data-root", "/not/read",
        "--base-manifest-sha256", "a" * 64, "--interval-seconds", "900"])
    monkeypatch.setattr(CotStore, "from_manifest_sha",
        lambda *_args, **_kwargs: pytest.fail("persistent CLI must reject before snapshot load"))
    with pytest.raises(SystemExit) as exc:
        cot_poll_live.main()
    assert exc.value.code == 2
    assert "scripts/system_manager.py start cot-poll" in capsys.readouterr().err
