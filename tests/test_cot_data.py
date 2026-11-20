from __future__ import annotations

import hashlib
import json
import time
from datetime import date, datetime, timedelta, timezone
import base64
import csv
import io
import zipfile
from pathlib import Path

import pytest

from fx.data.cot import CotStore, CotUnavailable
from scripts.cot_import_wayback import import_receipt
from scripts.cot_import_official_weekly import conservative_after, import_root as import_official_weekly
from scripts.cot_build_snapshot import main_build


def _store(tmp_path, rows, *, report_dates=None, requirement=None):
    requirement = requirement or {"eur_noncommercial": {"market_code": "099741", "report_type": "legacy",
        "category": "noncommercial", "series": "futures_only"}}
    source_files = {row["source_file"]: {"sha256": row["source_sha256"]}
                    for row in rows if row.get("source_file") and row.get("source_sha256")}
    manifest = {"schema": "fx-cot-snapshot-v1", "requirements": requirement,
                "report_dates": report_dates or {"legacy:futures_only": ["2023-01-03", "2023-01-06"]},
                "source_files": source_files, "observations": rows}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return CotStore(tmp_path, allow_test_fixture=True)


def _row(report_date, available, long, short, *, category="noncommercial", **extra):
    return {"market_code": "099741", "report_type": "legacy", "series": "futures_only",
            "report_date": report_date, "available_at_utc": available, "available_after_utc": None,
            "release_precision": "instant", "version_sha256": "v" * 64,
            "raw_row_sha256": "r" * 64, "source_sha256": "s" * 64,
            "categories": {category: {"long": long, "short": short, "spread": 0}},
            "open_interest": 1000, **extra}


def test_as_of_is_strict_and_uses_actual_report_dates_without_weekly_spacing(tmp_path):
    rows = [_row("2022-12-30", "2023-01-03T20:30:04.365Z", 100, 80),
            _row("2023-01-03", "2023-01-06T20:30:04.365Z", 120, 90),
            _row("2023-01-06", "2023-01-11T18:00:00Z", 130, 70)]
    store = _store(tmp_path, rows)
    before = store.as_of("099741", "legacy", "noncommercial", "2023-01-06T20:30:04.365Z")
    assert before.report_date == "2022-12-30"
    assert before.change_available is False
    after = store.as_of("099741", "legacy", "noncommercial", "2023-01-11T18:00:01Z")
    assert after.report_date == "2023-01-06"
    assert after.previous_report_date == "2023-01-03"
    assert (after.change_long, after.change_short, after.change_net) == (10, -20, 30)


def test_revision_is_invisible_before_its_update_and_selected_after(tmp_path):
    rows = [_row("2023-01-03", "2023-01-06T20:30:00Z", 100, 80),
            _row("2023-01-03", "2023-01-09T12:00:00Z", 101, 80, version_sha256="c" * 64)]
    store = _store(tmp_path, rows, report_dates={"legacy:futures_only": ["2023-01-03"]})
    before = store.as_of("099741", "legacy", "noncommercial", "2023-01-09T12:00:00Z")
    after = store.as_of("099741", "legacy", "noncommercial", "2023-01-09T12:00:01Z")
    assert before.long == 100
    assert after.long == 101
    assert after.version_sha256 == "c" * 64


def test_date_only_evidence_uses_conservative_upper_bound(tmp_path):
    row = _row("2023-01-03", None, 100, 80, available_after_utc="2023-01-07T05:00:00Z",
               release_precision="date_bound")
    store = _store(tmp_path, [row], report_dates={"legacy:futures_only": ["2023-01-03"]})
    with pytest.raises(CotUnavailable):
        store.as_of("099741", "legacy", "noncommercial", "2023-01-07T05:00:00Z")
    assert store.as_of("099741", "legacy", "noncommercial", "2023-01-07T05:00:01Z").long == 100


def test_missing_previous_global_report_does_not_compute_weekly_delta(tmp_path):
    rows = [_row("2023-01-03", "2023-01-06T20:30:00Z", 100, 80),
            _row("2023-01-06", "2023-01-11T18:00:00Z", 130, 70)]
    rows[0]["report_date"] = "2022-12-30"
    store = _store(tmp_path, rows, report_dates={"legacy:futures_only": ["2022-12-30", "2023-01-03", "2023-01-06"]})
    obs = store.as_of("099741", "legacy", "noncommercial", "2023-01-11T18:00:01Z")
    assert obs.previous_report_date == "2023-01-03"
    assert not obs.change_available
    assert obs.change_long is None
    assert "no matching" in obs.change_reason


def test_unverified_release_and_unknown_key_fail_closed(tmp_path):
    row = _row("2023-01-03", None, 100, 80)
    row.pop("available_after_utc")
    store = _store(tmp_path, [row], report_dates={"legacy:futures_only": ["2023-01-03"]})
    with pytest.raises(CotUnavailable, match="no verified public-availability bound"):
        store.as_of("099741", "legacy", "noncommercial", "2023-01-12T00:00:00Z")
    with pytest.raises(CotUnavailable, match="no reconciled rows in the pinned data snapshot"):
        store.as_of("088691", "legacy", "noncommercial", "2023-01-12T00:00:00Z")


def test_source_file_sha_is_verified_before_observation_is_returned(tmp_path):
    source = tmp_path / "source.txt"
    source.write_bytes(b"original")
    row = _row("2023-01-03", "2023-01-06T20:30:00Z", 100, 80,
               source_file="source.txt", source_sha256=hashlib.sha256(b"wrong").hexdigest(),
               raw_row_sha256="a" * 64, version_sha256="b" * 64)
    store = _store(tmp_path, [row], report_dates={"legacy:futures_only": ["2023-01-03"]})
    with pytest.raises(CotUnavailable, match="SHA-256 mismatch"):
        store.as_of("099741", "legacy", "noncommercial", "2023-01-07T00:00:00Z")


def test_runtime_requires_row_and_pinned_source_evidence(tmp_path):
    row = _row("2023-01-03", "2023-01-06T20:30:00Z", 100, 80)
    store = _store(tmp_path, [row])
    store.allow_test_fixture = False
    with pytest.raises(CotUnavailable, match="missing raw-row, version, or source-file SHA"):
        store.as_of("099741", "legacy", "noncommercial", "2023-01-07T00:00:00Z")


def test_ten_thousand_decisions_use_release_window_index(tmp_path):
    rows = []
    report_dates = []
    start = date(2014, 1, 7)
    for index in range(520):
        report_date = start + timedelta(days=7 * index)
        day = report_date.isoformat()
        report_dates.append(day)
        published = report_date + timedelta(days=3)
        rows.append(_row(day, f"{published.isoformat()}T20:30:00Z", 1000 + index, 500))
    store = _store(tmp_path, rows, report_dates={"legacy:futures_only": report_dates})
    start_at = time.perf_counter()
    for index in range(10_000):
        decision = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc) + timedelta(days=4 + index // 3, hours=16)
        store.as_of("099741", "legacy", "noncommercial", decision)
    elapsed = time.perf_counter() - start_at
    assert len(store._selection_cache) < 600
    assert elapsed < 3.0


def test_wayback_report_capture_is_value_checked_before_release_bound(tmp_path):
    market = "EURO FX - CHICAGO MERCANTILE EXCHANGE"
    html = (f"{market} Code-099741\n"
            "Commitments of Traders - Futures Only, January 28, 2014\n"
            "All  : 260,799: 86,963 72,616 6,663 126,816 118,340 220,442 197,619: 40,357 63,180\n"
            "Updated January 31, 2014\n").encode()
    htm_path = tmp_path / "20140201131910.htm"
    htm_path.write_bytes(html)
    receipt = {"stamp": "20140201131910", "file": htm_path.name,
               "original_url": "http://www.cftc.gov:80/dea/futures/deacmelf.htm",
               "memento_datetime": "Sat, 01 Feb 2014 13:19:10 GMT",
               "cdx_digest": base64.b32encode(hashlib.sha1(html).digest()).decode().rstrip("="),
               "sha256": hashlib.sha256(html).hexdigest()}
    receipt_path = tmp_path / "20140201131910.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    archive_root = tmp_path / "official"
    archive_root.mkdir()
    header = ["Market and Exchange Names", "As of Date in Form YYYY-MM-DD", "CFTC Contract Market Code",
              "Open Interest (All)", "Noncommercial Positions-Long (All)",
              "Noncommercial Positions-Short (All)", "Noncommercial Positions-Spreading (All)",
              "Commercial Positions-Long (All)", "Commercial Positions-Short (All)",
              " Total Reportable Positions-Long (All)", "Total Reportable Positions-Short (All)",
              "Nonreportable Positions-Long (All)", "Nonreportable Positions-Short (All)"]
    values = [market, "2014-01-28", "099741", "260799", "86963", "72616", "6663", "126816", "118340",
              "220442", "197619", "40357", "63180"]
    csv_bytes = (",".join(f'"{x}"' for x in header) + "\n" + ",".join(f'"{x}"' for x in values) + "\n").encode()
    with zipfile.ZipFile(archive_root / "deacot2014.zip", "w") as zf:
        zf.writestr("annual.txt", csv_bytes)
    imported = import_receipt(receipt_path, archive_root)
    assert len(imported["evidence"]) == 1
    assert imported["evidence"][0]["precision"] == "wayback_capture_upper_bound"
    assert imported["evidence"][0]["available_after_utc"] == "2014-02-01T13:19:10Z"

    receipt["cdx_digest"] = "A" * 32
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="CDX entity digest"):
        import_receipt(receipt_path, archive_root)


def test_official_weekly_uses_body_and_receipt_date_not_filename(tmp_path):
    weekly = tmp_path / "weekly" / "2014" / "futures"
    weekly.mkdir(parents=True)
    archive_root = tmp_path / "official"
    archive_root.mkdir()
    # The suffix deliberately says 11/29 although the dated index receipt and body
    # say 11/25. The importer must treat the receipt/body pair as authority.
    report = ("EURO FX - CHICAGO MERCANTILE EXCHANGE Code-099741\n"
              "Commitments of Traders - Futures Only, November 25, 2014\n"
              "All : 260799 86963 72616 6663 126816 118340 220442 197619 40357 63180\n"
              "Updated November 28, 2014\n").encode()
    path = weekly / "deacmelf112914.htm"
    path.write_bytes(report)
    receipt = {"report_date_in_request": "2014-11-25", "final_url": "https://www.cftc.gov/test.htm",
               "sha256": hashlib.sha256(report).hexdigest(), "bytes": len(report)}
    path.with_suffix(".json").write_text(json.dumps(receipt), encoding="utf-8")

    header = ["Market and Exchange Names", "As of Date in Form YYYY-MM-DD", "CFTC Contract Market Code",
              "Open Interest (All)", "Noncommercial Positions-Long (All)",
              "Noncommercial Positions-Short (All)", "Noncommercial Positions-Spreading (All)",
              "Commercial Positions-Long (All)", "Commercial Positions-Short (All)",
              " Total Reportable Positions-Long (All)", "Total Reportable Positions-Short (All)",
              "Nonreportable Positions-Long (All)", "Nonreportable Positions-Short (All)"]
    values = ["EURO FX - CHICAGO MERCANTILE EXCHANGE", "2014-11-25", "099741", "260799", "86963",
              "72616", "6663", "126816", "118340", "220442", "197619", "40357", "63180"]
    annual = (",".join(f'"{x}"' for x in header) + "\n" +
              ",".join(f'"{x}"' for x in values) + "\n").encode()
    with zipfile.ZipFile(archive_root / "deacot2014.zip", "w") as zf:
        zf.writestr("annual.txt", annual)
    imported = import_official_weekly(tmp_path / "weekly", archive_root)
    assert imported["rejected"] == []
    assert len(imported["availability"]) == 1
    observation = imported["availability"][0]
    assert observation["report_date"] == "2014-11-25"
    assert observation["available_after_utc"] == "2014-11-29T05:00:00Z"
    assert observation["precision"] == "official_footer_date"
    assert observation["row_match"] is True


def test_official_footer_upper_bound_respects_dst_and_is_not_an_instant():
    assert conservative_after("2024-03-09") == "2024-03-10T05:00:00Z"
    assert conservative_after("2024-11-02") == "2024-11-03T04:00:00Z"


def test_pre_write_timestamps_never_grant_historical_availability(tmp_path):
    archive_root, pre_root = tmp_path / "archives", tmp_path / "pre"
    archive_root.mkdir()
    pre_root.mkdir()
    header = ["Market and Exchange Names", "As of Date in Form YYYY-MM-DD", "CFTC Contract Market Code",
              "Open Interest (All)", "Noncommercial Positions-Long (All)",
              "Noncommercial Positions-Short (All)", "Noncommercial Positions-Spreading (All)",
              "Commercial Positions-Long (All)", "Commercial Positions-Short (All)",
              " Total Reportable Positions-Long (All)", "Total Reportable Positions-Short (All)",
              "Nonreportable Positions-Long (All)", "Nonreportable Positions-Short (All)"]
    values = ["EURO FX - CHICAGO MERCANTILE EXCHANGE", "2023-01-03", "099741", "260799", "86963",
              "72616", "6663", "126816", "118340", "220442", "197619", "40357", "63180"]
    annual = (",".join(f'"{x}"' for x in header) + "\n" +
              ",".join(f'"{x}"' for x in values) + "\n").encode()
    archive_path = archive_root / "deacot2023.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("annual.txt", annual)
    archive_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    (archive_root / "archive-manifest.json").write_text(json.dumps({"archives": [{
        "series": "legacy_futures_only", "year": 2023, "path": "deacot2023.zip",
        "sha256": archive_sha, "url": "https://www.cftc.gov/test.zip"}]}), encoding="utf-8")
    pre_row = {"cftc_contract_market_code": "099741", "report_date_as_yyyy_mm_dd": "2023-01-03",
               "futonly_or_combined": "Futures Only", "open_interest_all": "260799",
               "noncomm_positions_long_all": "86963", "noncomm_positions_short_all": "72616",
               "noncomm_postions_spread_all": "6663", "comm_positions_long_all": "126816",
               "comm_positions_short_all": "118340", "nonrept_positions_long_all": "40357",
               "nonrept_positions_short_all": "63180", ":created_at": "2023-01-06T21:00:00+00:00",
               ":updated_at": "2023-01-06T21:00:00+00:00"}
    (pre_root / "pre-legacy-000000.json").write_text(json.dumps([pre_row]), encoding="utf-8")
    for family in ("disaggregated", "tff"):
        (pre_root / f"pre-{family}-000000.json").write_text("[]", encoding="utf-8")

    summary = main_build(tmp_path / "bundle", archive_root, pre_root, None, None, 2023, 2023)
    manifest_path = tmp_path / "bundle" / summary["manifest"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    build_info = manifest["build_info"]
    assert build_info["release_time_policy"] == "ny_next_session_open_v1"
    assert "not the release-time gate" in build_info["date_only_bound_interpretation"]
    assert "verified_instant" in build_info["release_time_semantics"]["eligible_precisions"]
    assert "official_footer_date" in build_info["release_time_semantics"]["eligible_precisions"]
    row = next(item for item in manifest["observations"] if item["market_code"] == "099741")
    assert row["pre_write_created_at"] == "2023-01-06T21:00:00+00:00"
    assert row["pre_write_updated_at"] == "2023-01-06T21:00:00+00:00"
    assert row["available_at_utc"] is None
    assert row["available_after_utc"] is None
    assert row["release_precision"] == "unknown"
