from __future__ import annotations

from datetime import date, timedelta
import hashlib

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


def test_shadow_extension_keeps_52_report_history_continuous_across_years(tmp_path):
    base_date = date(2023, 12, 26)
    base = _store(tmp_path / "base", [_row(base_date.isoformat(), "2023-12-30T05:00:00Z", 100)],
                  [base_date.isoformat()])
    rows, dates = [], []
    start = date(2024, 1, 2)
    for index in range(104):
        day = start + timedelta(days=7 * index)
        day_text = day.isoformat()
        dates.append(day_text)
        row = _row(day_text, (day + timedelta(days=4)).isoformat() + "T05:00:00Z", 100 + index)
        row["version_sha256"] = hashlib.sha256(f"version-{index}".encode()).hexdigest()
        row["raw_row_sha256"] = hashlib.sha256(f"row-{index}".encode()).hexdigest()
        row["source_sha256"] = hashlib.sha256(f"source-{index}".encode()).hexdigest()
        rows.append(row)
    extension = _store(tmp_path / "extension", rows, dates,
        build_info={"extension_of_base_manifest_sha256": base.manifest_sha256})
    store = CotExtensionStore(base, extension,
        expected_base_manifest_sha256=base.manifest_sha256,
        expected_extension_manifest_sha256=extension.manifest_sha256)
    history = store.history("099741", "legacy", "noncommercial", "2026-01-01T00:00:00Z", count=52)
    assert len(history) == 52
    assert history[0].report_date == "2024-12-31"
    assert history[-1].report_date == "2025-12-23"
    assert all(history[i].previous_report_date == history[i - 1].report_date
               for i in range(1, len(history)))


def test_shadow_loader_opens_reviewed_base_extension_and_live_pin(tmp_path, monkeypatch):
    from fx.data.cot_live import feed_id_for_manifest_sha
    from fx.data import config
    from fx.strategies import loader

    base = _store(tmp_path / "base-fixture", [_row("2023-12-26", "2023-12-30T05:00:00Z", 100)],
                  ["2023-12-26"])
    extension = _store(tmp_path / "extension-fixture", [
        _row("2024-01-02", "2024-01-06T05:00:00Z", 120),
        _row("2024-01-09", "2024-01-13T05:00:00Z", 140)],
        ["2024-01-02", "2024-01-09"],
        build_info={"extension_of_base_manifest_sha256": base.manifest_sha256})
    root = tmp_path / "cot"
    for store in (base, extension):
        path = root / "snapshots" / store.manifest_sha256 / "manifest.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(store._manifest_bytes)
    monkeypatch.setattr(config, "cot_data_dir", lambda: root)
    monkeypatch.setattr(loader, "REVIEWED_SHADOW_COT_EXTENSION_SHA256", extension.manifest_sha256)
    feed_id = feed_id_for_manifest_sha(base.manifest_sha256)
    binding = {"cot_data_manifest_sha256": base.manifest_sha256, "cot_live_feed_id": feed_id}
    store = loader.open_live_cot_store(binding, extension_manifest_sha256=extension.manifest_sha256)
    assert store.base_manifest_sha256 == base.manifest_sha256
    assert store.extension_manifest_sha256 == extension.manifest_sha256
    assert store.live_feed_id == feed_id


def test_second_round_loader_uses_frozen_release_policy_for_base_extension_and_live(tmp_path, monkeypatch):
    from fx.data.cot_live import CotLiveStore, feed_id_for_manifest_sha
    from fx.data import config
    from fx.strategies import loader

    policy = "ny_next_session_open_v1"
    base_row = _row("2023-12-26", "2023-12-30T05:00:00Z", 100)
    ext_row = _row("2024-01-02", "2024-01-06T05:00:00Z", 120)
    base = _store(tmp_path / "base-policy", [base_row], ["2023-12-26"])
    extension = _store(tmp_path / "extension-policy", [ext_row], ["2024-01-02"],
        build_info={"extension_of_base_manifest_sha256": base.manifest_sha256})
    root = tmp_path / "cot-policy"
    for snapshot in (base, extension):
        path = root / "snapshots" / snapshot.manifest_sha256 / "manifest.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(snapshot._manifest_bytes)
    monkeypatch.setattr(config, "cot_data_dir", lambda: root)
    monkeypatch.setattr(loader, "REVIEWED_SHADOW_COT_EXTENSION_SHA256", extension.manifest_sha256)
    feed_id = feed_id_for_manifest_sha(base.manifest_sha256)
    base_reader = CotStore.from_manifest_sha(root, base.manifest_sha256,
                                             release_time_policy=policy)
    live_root = root / "live" / feed_id
    live = CotLiveStore(base_reader, live_root, release_time_policy=policy)
    (live_root / "HEAD.json").write_bytes(live._head_bytes)

    store = loader.open_second_round_cot_store({
        "cot_data_manifest_sha256": base.manifest_sha256,
        "cot_live_feed_id": feed_id,
        "release_time_policy": policy,
    }, extension.manifest_sha256, live_index_sha256=live.live_manifest_sha256)

    assert store.release_time_policy == policy
    assert store._base_store.release_time_policy == policy
    assert store._extension_store.release_time_policy == policy
    assert store._live_store.release_time_policy == policy
    assert store._view.release_time_policy == policy


def test_warmup_prefix_connects_2013_to_base_for_explicit_52_report_history(tmp_path):
    import pandas as pd
    from datetime import date, timedelta
    from fx.data.cot_context import adapt_strategy, validate_cot_evidence
    from fx.data.cot_prefix import CotWarmupStore

    prefix_rows = []
    for index, (day_text, long) in enumerate((("2013-12-17", 80), ("2013-12-24", 85),
                                               ("2013-12-31", 90))):
        day = date.fromisoformat(day_text)
        row = _row(day_text, (day + timedelta(days=3)).isoformat() + "T20:00:00Z", long)
        row["version_sha256"] = hashlib.sha256(f"prefix-version-{index}".encode()).hexdigest()
        row["raw_row_sha256"] = hashlib.sha256(f"prefix-row-{index}".encode()).hexdigest()
        row["source_sha256"] = hashlib.sha256(f"prefix-source-{index}".encode()).hexdigest()
        prefix_rows.append(row)
    prefix = _store(tmp_path / "prefix", prefix_rows,
                    ["2013-12-17", "2013-12-24", "2013-12-31"])

    dates, rows = [], []
    for index in range(51):
        day = date(2014, 1, 7) + timedelta(days=7 * index)
        text = day.isoformat()
        dates.append(text)
        row = _row(text, (day + timedelta(days=3)).isoformat() + "T20:00:00Z", 100 + index)
        row["version_sha256"] = hashlib.sha256(f"base-version-{index}".encode()).hexdigest()
        row["raw_row_sha256"] = hashlib.sha256(f"base-row-{index}".encode()).hexdigest()
        row["source_sha256"] = hashlib.sha256(f"base-source-{index}".encode()).hexdigest()
        rows.append(row)
    main = _store(tmp_path / "main", rows, dates)
    requirement = [{"id": "eur", "contract_code": "099741", "report_type": "legacy",
        "category": "noncommercial", "series": "futures_only", "fields": ["change_net"],
        "minimum_history_reports": 52}]
    store = CotWarmupStore(main, prefix.manifest_sha256, requirement, lambda _sha: prefix)

    class Strategy:
        COT_REQUIREMENTS = requirement
        def on_bar(self, ctx):
            return ctx.cot.history("eur", lookback_reports=52)

    class Context:
        symbol = "EURUSD"
        position = None
        now = pd.Timestamp("2015-01-02T00:00:00Z")
        def bars(self, *_args):
            return ()

    adapted = adapt_strategy(Strategy(), store)
    rows = adapted.on_bar(Context())
    assert len(rows) == 52
    assert rows[0].report_date == "2013-12-31"
    assert rows[1].report_date == "2014-01-07"
    assert rows[1].previous_report_date == rows[0].report_date
    assert rows[1].previous_version_sha256 == rows[0].version_sha256
    assert rows[1].change_net == (rows[1].long - rows[1].short) - (rows[0].long - rows[0].short)
    evidence = adapted.evidence()
    assert evidence["warmup_manifest_sha256"] == prefix.manifest_sha256
    assert set(evidence["source_file_sha256s"]) >= {prefix_rows[-1]["source_sha256"], rows[1].source_sha256}
    binding = {"cot_data_manifest_sha256": main.manifest_sha256,
        "cot_warmup_manifest_sha256": prefix.manifest_sha256,
        "requirements": requirement, "requirements_sha256": evidence["requirements_sha256"]}
    assert validate_cot_evidence(evidence, binding)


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
