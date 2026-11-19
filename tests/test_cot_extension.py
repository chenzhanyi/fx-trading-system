from __future__ import annotations

import pytest
from types import SimpleNamespace

from fx.data.cot import CotStore, CotUnavailable
from fx.data.cot_extension import CotExtensionStore


def _row(day: str, available: str, long: int):
    return {"market_code": "099741", "report_type": "legacy", "series": "futures_only",
            "report_date": day, "available_at_utc": available, "available_after_utc": None,
            "release_precision": "official_footer_date", "version_sha256": "a" * 64,
            "raw_row_sha256": "b" * 64, "source_sha256": "c" * 64,
            "categories": {"noncommercial": {"long": long, "short": 50, "spread": 1}},
            "open_interest": 1000}


def _store(root, rows, dates, *, build_info=None):
    root.mkdir(parents=True, exist_ok=True)
    manifest = {"schema": "fx-cot-snapshot-v1", "requirements": {},
                "report_dates": {"legacy:futures_only": dates}, "source_files": {},
                "observations": rows, "build_info": build_info or {}}
    return CotStore(root, manifest, allow_test_fixture=True)


def test_extension_is_pinned_independent_and_strictly_as_of(tmp_path):
    base = _store(tmp_path / "base", [
        _row("2023-12-26", "2023-12-29T20:00:00Z", 100)], ["2023-12-26"])
    extension = _store(tmp_path / "extension", [
        _row("2024-01-02", "2024-01-06T05:00:00Z", 120),
        _row("2024-01-09", "2024-01-13T05:00:00Z", 140)],
        ["2024-01-02", "2024-01-09"],
        build_info={"extension_of_base_manifest_sha256": base.manifest_sha256})
    store = CotExtensionStore(base, extension,
        expected_base_manifest_sha256=base.manifest_sha256,
        expected_extension_manifest_sha256=extension.manifest_sha256)

    before = store.as_of("099741", "legacy", "noncommercial", "2024-01-06T05:00:00Z")
    assert before.report_date == "2023-12-26"
    after = store.as_of("099741", "legacy", "noncommercial", "2024-01-06T05:00:01Z")
    assert after.report_date == "2024-01-02"
    assert after.base_manifest_sha256 == base.manifest_sha256
    assert after.extension_manifest_sha256 == extension.manifest_sha256
    assert after.composite_manifest_sha256 == store.composite_manifest_sha256
    assert store._report_date_index["legacy:futures_only"] == (
        "2023-12-26", "2024-01-02", "2024-01-09")
    assert store.history("099741", "legacy", "noncommercial", "2024-01-13T05:00:01Z")[-1].report_date == "2024-01-09"
    at_bound = store.as_of("099741", "legacy", "noncommercial", "2024-01-13T05:00:00Z")
    assert at_bound.report_date == "2024-01-02"  # equality is excluded


def test_extension_rejects_wrong_base_pin_and_calendar_overlap(tmp_path):
    base = _store(tmp_path / "base", [_row("2023-12-26", "2023-12-29T20:00:00Z", 100)],
                  ["2023-12-26"])
    extension = _store(tmp_path / "extension", [_row("2024-01-02", "2024-01-06T05:00:00Z", 120)],
                       ["2024-01-02"], build_info={"extension_of_base_manifest_sha256": "0" * 64})
    with pytest.raises(ValueError, match="not bound"):
        CotExtensionStore(base, extension)

    overlap = _store(tmp_path / "overlap", [_row("2023-12-26", "2024-01-06T05:00:00Z", 120)],
                     ["2023-12-26"], build_info={"extension_of_base_manifest_sha256": base.manifest_sha256})
    with pytest.raises(ValueError, match="overlaps"):
        CotExtensionStore(base, overlap)


def test_timeline_keeps_extension_calendar_when_live_head_has_new_receipt(tmp_path):
    base = _store(tmp_path / "base", [_row("2023-12-26", "2023-12-29T20:00:00Z", 100)],
                  ["2023-12-26"])
    extension = _store(tmp_path / "extension", [
        _row("2024-01-02", "2024-01-06T05:00:00Z", 120),
        _row("2024-01-09", "2024-01-13T05:00:00Z", 140)],
        ["2024-01-02", "2024-01-09"],
        build_info={"extension_of_base_manifest_sha256": base.manifest_sha256})
    live_row = _row("2024-01-16", "2024-01-20T05:00:00Z", 155)
    live_row.update({"_base_manifest_sha256": base.manifest_sha256,
                     "_live_manifest_sha256": "e" * 64,
                     "_composite_manifest_sha256": "f" * 64,
                     "_live_release_receipt_sha256": "d" * 64})
    equal_overlap = _row("2024-01-02", "2024-01-07T05:00:00Z", 120)
    equal_overlap.update({"_base_manifest_sha256": base.manifest_sha256,
                          "_live_manifest_sha256": "e" * 64,
                          "_composite_manifest_sha256": "f" * 64,
                          "_live_release_receipt_sha256": "d" * 64})
    live_view = _store(tmp_path / "live", [equal_overlap, live_row],
        ["2023-12-26", "2024-01-02", "2024-01-09", "2024-01-16"])
    live = SimpleNamespace(base_manifest_sha256=base.manifest_sha256,
        live_manifest_sha256="e" * 64, feed_id="feed-1", _view=live_view,
        source_file_sha256s=())
    store = CotExtensionStore(base, extension, live_store=live,
                              expected_live_manifest_sha256="e" * 64)

    assert store._report_date_index["legacy:futures_only"][-2:] == ("2024-01-09", "2024-01-16")
    before = store.as_of("099741", "legacy", "noncommercial", "2024-01-20T05:00:00Z")
    assert before.report_date == "2024-01-09"
    after = store.as_of("099741", "legacy", "noncommercial", "2024-01-20T05:00:01Z")
    assert after.report_date == "2024-01-16"
    assert after.previous_report_date == "2024-01-09"
    assert after.base_manifest_sha256 == base.manifest_sha256
    assert after.extension_manifest_sha256 == extension.manifest_sha256
    assert after.live_manifest_sha256 == "e" * 64
    assert after.live_release_receipt_sha256 == "d" * 64

    changed = dict(equal_overlap)
    changed["categories"] = {"noncommercial": {"long": 121, "short": 50, "spread": 1}}
    changed_view = _store(tmp_path / "live-changed", [changed, live_row],
        ["2023-12-26", "2024-01-02", "2024-01-09", "2024-01-16"])
    changed_live = SimpleNamespace(base_manifest_sha256=base.manifest_sha256,
        live_manifest_sha256="e" * 64, feed_id="feed-1", _view=changed_view,
        source_file_sha256s=())
    with pytest.raises(ValueError, match="correction notice"):
        CotExtensionStore(base, extension, live_store=changed_live)
