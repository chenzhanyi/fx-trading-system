from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from fx.data.cot import CotStore, CotUnavailable
from fx.data.cot_live import CotLiveStore, append_official_release
from fx.data.cot_context import (adapt_strategy, validate_cot_evidence,
                                 _canonical_hash)
from scripts.cot_build_snapshot import (release_time_build_info, select_release_candidate,
                                        validate_importer_precision)


CODE = "099741"
TYPE = "legacy"
CATEGORY = "noncommercial"
SERIES = "futures_only"
POLICY = "ny_next_session_open_v1"


def _row(report_date, version, *, precision="official_footer_date", updated="2021-03-05",
         published=None, after="2021-03-06T05:00:00Z", long=100, source=None):
    return {
        "market_code": CODE, "report_type": TYPE, "series": SERIES,
        "report_date": report_date, "release_updated_local_date": updated,
        "available_at_utc": published, "available_after_utc": after,
        "release_precision": precision, "version_sha256": version * 64,
        "raw_row_sha256": "c" * 64, "source_sha256": source or "d" * 64,
        "release_evidence_sha256": "e" * 64,
        "categories": {CATEGORY: {"long": long, "short": 60, "spread": 2}},
        "open_interest": 1000,
    }


def _store(tmp_path, rows, *, dates=None):
    manifest = {"schema": "fx-cot-snapshot-v1", "requirements": {},
        "report_dates": {f"{TYPE}:{SERIES}": dates or sorted({row["report_date"] for row in rows})},
        "source_files": {}, "observations": rows}
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode() + b"\n"
    return CotStore(tmp_path, manifest, allow_test_fixture=True), hashlib.sha256(raw).hexdigest()


def _get(store, when):
    return store.as_of(CODE, TYPE, CATEGORY, when, series=SERIES)


def test_next_ny_session_open_uses_calendar_day_then_sun_to_thu_and_dst():
    assert CotStore._next_ny_session_open("2021-03-05").isoformat() == "2021-03-07T22:00:00+00:00"
    assert CotStore._next_ny_session_open("2020-11-06").isoformat() == "2020-11-08T22:00:00+00:00"
    assert CotStore._next_ny_session_open("2021-03-03").isoformat() == "2021-03-04T22:00:00+00:00"
    assert CotStore._next_ny_session_open("2021-03-08").isoformat() == "2021-03-09T22:00:00+00:00"
    assert CotStore._next_ny_session_open("2021-03-12").isoformat() == "2021-03-14T21:00:00+00:00"


def test_builder_prefers_verified_publication_instant_over_earlier_derived_bound():
    exact = {"available_at_utc": "2021-03-07T23:00:00Z", "available_after_utc": None,
             "precision": "verified_instant", "evidence_kind": "official"}
    date_only = {"available_at_utc": None, "available_after_utc": "2021-03-06T05:00:00Z",
                 "precision": "official_footer_date", "evidence_kind": "official_weekly"}
    assert select_release_candidate([date_only, exact]) is exact
    assert select_release_candidate([date_only]) is date_only


def test_new_snapshot_metadata_separates_legacy_bound_policy_and_exact_sources():
    info = release_time_build_info()
    assert info["release_time_policy"] == POLICY
    date_semantics = info["date_only_bound_interpretation"]
    assert "legacy available_after_utc" in date_semantics
    assert "not the release-time gate" in date_semantics
    semantics = info["release_time_semantics"]
    assert "official_footer_date" in semantics["eligible_precisions"]
    assert "wayback_capture_upper_bound" in semantics["eligible_precisions"]
    exact = semantics["exact_publication_instant"]
    assert set(exact["accepted_precisions"]) == {
        "verified_instant", "official_release_instant", "verified_publication_instant"}
    assert "independently verified, hash-pinned" in exact["qualification"]
    assert "emit date/capture precision only" in exact["current_builder_inputs"]


def test_native_snapshot_builder_rejects_exact_claims_from_date_capture_importers():
    validate_importer_precision({"precision": "official_footer_date"}, "official_weekly_evidence")
    validate_importer_precision({"precision": "wayback_capture_upper_bound"}, "wayback_release_index")
    with pytest.raises(ValueError, match="cannot establish exact publication precision"):
        validate_importer_precision({"precision": "verified_instant"}, "official_weekly_evidence")
    with pytest.raises(ValueError, match="cannot establish exact publication precision"):
        validate_importer_precision({"precision": "verified_publication_instant"}, "wayback_release_index")


def test_date_only_open_is_inclusive_while_legacy_view_keeps_old_bound(tmp_path):
    row = _row("2021-03-02", "a", updated="2021-03-05")
    old, manifest_sha = _store(tmp_path, [row])
    policy = old.with_release_time_policy(POLICY)
    open_at = "2021-03-07T22:00:00Z"

    assert old.manifest_sha256 == policy.manifest_sha256 == manifest_sha
    assert _get(old, "2021-03-06T05:00:01Z").report_date == "2021-03-02"
    with pytest.raises(CotUnavailable):
        _get(policy, "2021-03-07T21:59:59.999999Z")
    obs = _get(policy, open_at)
    assert obs.release_time_status == "發布時刻保守估計"
    assert obs.release_date_local == "2021-03-05"
    assert obs.estimated_session_open_utc == open_at
    assert obs.available_at_utc is None
    assert obs.available_after_utc == "2021-03-06T05:00:00Z"


def test_wayback_capture_is_a_separate_strict_gate_from_inclusive_session_open(tmp_path):
    row = _row("2021-03-02", "a", precision="wayback_capture_upper_bound",
               updated="2021-03-03", after="2021-03-04T22:00:00Z")
    store, _ = _store(tmp_path, [row])
    policy = store.with_release_time_policy(POLICY)
    # Thursday 17:00 ET is the date estimate; the WARC was first captured at it.
    with pytest.raises(CotUnavailable):
        _get(policy, "2021-03-04T22:00:00Z")
    obs = _get(policy, "2021-03-04T22:00:00.000001Z")
    assert obs.estimated_session_open_utc == "2021-03-04T22:00:00Z"
    assert obs.evidence_available_after_utc == "2021-03-04T22:00:00Z"


def test_actual_publication_and_later_correction_receipt_are_both_strict(tmp_path):
    row = _row("2021-03-02", "a", precision="verified_instant",
               updated="2021-03-03", published="2021-03-04T15:00:00Z",
               after="2021-03-04T18:00:00Z")
    store, _ = _store(tmp_path, [row])
    policy = store.with_release_time_policy(POLICY)
    with pytest.raises(CotUnavailable):
        _get(policy, "2021-03-04T15:00:00Z")
    with pytest.raises(CotUnavailable):
        _get(policy, "2021-03-04T18:00:00Z")
    obs = _get(policy, "2021-03-04T18:00:00.000001Z")
    assert obs.release_time_status == "已核實發布時刻"
    assert obs.available_at_utc == "2021-03-04T15:00:00Z"
    assert obs.evidence_available_after_utc == "2021-03-04T18:00:00Z"
    assert obs.estimated_session_open_utc is None


def test_old_live_release_row_gets_footer_from_parent_manifest_without_rewriting_bytes(tmp_path):
    history_root = tmp_path / "history"
    history_root.mkdir()
    annual, receipt = b"annual", b"history-proof"
    (history_root / "annual.bin").write_bytes(annual)
    (history_root / "receipt.bin").write_bytes(receipt)
    annual_sha, receipt_sha = hashlib.sha256(annual).hexdigest(), hashlib.sha256(receipt).hexdigest()
    base_row = {**_row("2023-11-03", "a", precision="verified_instant",
                       published="2023-11-08T20:30:00Z", after=None),
        "source_file": "annual.bin", "source_sha256": annual_sha,
        "release_evidence_file": "receipt.bin", "release_evidence_sha256": receipt_sha,
        "raw_row_sha256": hashlib.sha256(b"historic-row").hexdigest()}
    base_manifest = {"schema": "fx-cot-snapshot-v1", "requirements": {},
        "report_dates": {f"{TYPE}:{SERIES}": ["2023-11-03"]},
        "source_files": {"annual.bin": {"sha256": annual_sha},
                         "receipt.bin": {"sha256": receipt_sha}},
        "observations": [base_row]}
    base_raw = json.dumps(base_manifest, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    (history_root / "manifest.json").write_bytes(base_raw)
    historical = CotStore(history_root)
    live_root = tmp_path / "live"
    report = (b"EURO FX - CHICAGO MERCANTILE EXCHANGE Code-099741\n"
        b"Commitments of Traders - Futures Only, November 10, 2026\n"
        b"All : 1000 150 80 5 300 250 0 550 100 90\n"
        b"Updated November 16, 2026\n")
    receipt_obj = {"final_url": "https://www.cftc.gov/dea/futures/deacmelf.htm",
        "report_date_in_request": "2026-11-10", "retrieved_at_utc": "2026-11-19T19:36:03.599922Z",
        "sha256": hashlib.sha256(report).hexdigest(), "bytes": len(report),
        "official_family": "deacmelf", "official_report_dates": ["2023-11-03", "2026-11-10"]}
    receipt_raw = json.dumps(receipt_obj, sort_keys=True, separators=(",", ":")).encode()
    appended = append_official_release(live_root, historical, report, receipt_raw, TYPE, SERIES)
    release_manifest_path = live_root / "releases" / appended["release_manifest_sha256"] / "manifest.json"
    release_raw_before = release_manifest_path.read_bytes()
    release_obj = json.loads(release_raw_before)
    assert "release_updated_local_date" not in release_obj["observations"][0]
    assert release_obj["updated_local_date"] == "2026-11-16"

    policy_history = historical.with_release_time_policy(POLICY)
    live = CotLiveStore(policy_history, live_root, index_sha256=appended["head_sha256"],
                        release_time_policy=POLICY)
    open_at = "2026-11-17T22:00:00Z"
    assert _get(live, "2026-11-19T19:36:03.599922Z").report_date == "2023-11-03"
    obs = _get(live, "2026-11-19T19:36:03.599923Z")
    assert obs.report_date == "2026-11-10"
    assert obs.release_date_local == "2026-11-16"
    assert obs.estimated_session_open_utc == open_at
    assert obs.evidence_available_after_utc == "2026-11-19T19:36:03.599922Z"
    assert release_manifest_path.read_bytes() == release_raw_before


def test_policy_rejects_unverified_exact_timestamp_and_unknown_date(tmp_path):
    rows = [_row("2021-03-02", "a", precision="instant", published="2021-03-04T15:00:00Z"),
            _row("2021-03-03", "b", precision="unknown", updated=None)]
    store, _ = _store(tmp_path, rows)
    policy = store.with_release_time_policy(POLICY)
    with pytest.raises(CotUnavailable):
        _get(policy, "2021-04-01T00:00:00Z")


def test_mixed_revision_cache_chooses_only_released_version_in_asof_and_history(tmp_path):
    first = _row("2021-03-02", "a", updated="2021-03-03", after="2021-03-04T22:00:00Z", long=100)
    revision = _row("2021-03-02", "b", updated="2021-03-08", after="2021-03-09T22:00:00Z", long=120)
    store, _ = _store(tmp_path, [first, revision])
    policy = store.with_release_time_policy(POLICY)
    assert _get(policy, "2021-03-04T22:00:00Z").long == 100
    assert _get(policy, "2021-03-09T21:59:59Z").long == 100
    assert _get(policy, "2021-03-09T22:00:00Z").long == 120
    assert policy.history(CODE, TYPE, CATEGORY, "2021-03-09T22:00:00Z", series=SERIES)[-1].long == 120
    # The legacy cache/view remains pinned to its original strict midnight gate.
    assert _get(store, "2021-03-06T05:00:01Z").long == 100


def test_current_pointer_defaults_new_policy_but_manifest_pin_defaults_legacy(tmp_path):
    row = _row("2021-03-02", "a", updated="2021-03-05")
    manifest = {"schema": "fx-cot-snapshot-v1", "requirements": {},
        "report_dates": {f"{TYPE}:{SERIES}": [row["report_date"]]},
        "source_files": {}, "observations": [row]}
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode() + b"\n"
    digest = hashlib.sha256(raw).hexdigest()
    path = tmp_path / "snapshots" / digest
    path.mkdir(parents=True)
    (path / "manifest.json").write_bytes(raw)
    (tmp_path / "CURRENT.json").write_text(json.dumps({"schema": "fx-cot-active-snapshot-v1",
        "manifest": f"snapshots/{digest}/manifest.json", "snapshot_sha256": digest}))
    current = CotStore.from_current(tmp_path, verify_sources=False)
    frozen = CotStore.from_manifest_sha(tmp_path, digest, verify_sources=False)
    assert current.release_time_policy == POLICY
    assert frozen.release_time_policy is None
    assert current.manifest_sha256 == frozen.manifest_sha256 == digest
    assert _get(frozen, "2021-03-06T05:00:01Z").report_date == "2021-03-02"
    with pytest.raises(CotUnavailable):
        _get(current, "2021-03-06T05:00:01Z")


def test_context_evidence_binds_policy_boundary_and_rejects_estimate_tampering(tmp_path):
    row = _row("2021-03-02", "a", updated="2021-03-05")
    store, _ = _store(tmp_path, [row])
    store = store.with_release_time_policy(POLICY)
    requirements = [{"id": "eur_cot", "contract_code": CODE, "report_type": TYPE,
        "category": CATEGORY, "series": SERIES, "fields": ["long"]}]

    class Strategy:
        COT_REQUIREMENTS = requirements
        def on_bar(self, ctx):
            return ctx.cot.as_of("eur_cot").long

    class Context:
        now = "2021-03-07T22:00:00Z"

    adapted = adapt_strategy(Strategy(), store)
    assert adapted.on_bar(Context()) == 100
    evidence = adapted.evidence()
    binding = {"cot_data_manifest_sha256": store.manifest_sha256,
        "requirements_sha256": _canonical_hash(requirements),
        "requirements": requirements, "release_time_policy": POLICY}
    assert validate_cot_evidence(evidence, binding)
    assert evidence["release_time_policy"] == POLICY
    obs = evidence["observations"][0]
    assert obs["estimated_session_open_utc"] == Context.now
    assert obs["release_time_status"] == "發布時刻保守估計"

    tampered = json.loads(json.dumps(evidence))
    tampered["observations"][0]["estimated_session_open_utc"] = "2021-03-06T22:00:00Z"
    tampered["evidence_sha256"] = _canonical_hash({k: v for k, v in tampered.items()
                                                     if k != "evidence_sha256"})
    assert not validate_cot_evidence(tampered, binding)
