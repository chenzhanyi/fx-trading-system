from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from fx.backtest.segments import HoldoutError, HoldoutPass, check_run
from fx.data import config as data_config
from fx.screen import v2_lineage, v2_rules
from fx.screen.v2_lineage import LineageError, LineageLedger
from fx.screen.v2_second_round import (_execute_family, _production_holdout_provider,
                                       _reconcile_snapshot, minimum_holdout_trades)
from fx.screen.v2_rules import canonical_hash, snapshot_for_submission

H1, H2 = "1" * 64, "2" * 64
SOURCE = {"references": [{"uri": "original-idea:alpha", "sha256": H1}]}
EVIDENCE = {"tunable_parameters": True,
            "references": [{"uri": "rule-sheet:alpha", "sha256": H2}]}
FINGERPRINTS = {"sheet_sha256": H1, "code_sha256": H2}


def _cost_pin(spread_price=0.00002, symbol="EURUSD"):
    """A synthetic holdout cost pin: every UTC weekday/hour bucket carries the same spread."""
    buckets = {f"{d}/{h:02d}": {"weekday": d, "hour_utc": h, "spread_price": spread_price}
               for d in range(7) for h in range(24)}
    return {"cost_model_id": "holdout_cost_real03_how_v1", "profile_sha256": "f" * 64,
            "profile_cutoff_utc": "2026-12-01T00:00:00+00:00",
            "profile": {"symbols": {symbol: {"buckets": buckets}}}}


def _rules(enabled=True):
    cfg = v2_rules.load_rules().config
    cfg["enabled"] = enabled
    return v2_rules.RulesSnapshot("two_round_v2" if enabled else v2_rules.LEGACY_RULESET_ID,
                                  enabled, canonical_hash(cfg), v2_rules.canonical_json(cfg),
                                  "v2" if enabled else "legacy")


def _registered(path, *, code="alpha_i01", family="alpha", symbol="EURUSD", version_id="alpha_i01:v1"):
    db = LineageLedger(path)
    db.register_family(symbol, family, "B", SOURCE, version_evidence=EVIDENCE,
                       strategy_code=code, version_id=version_id, freeze_fingerprints=FINGERPRINTS)
    db.reserve_first_round(symbol, family, version_id, "screen-request", FINGERPRINTS,
                           snapshot_for_submission())
    return db


def test_holdout_guard_legacy_metadata_does_not_activate_until_v2_entry(tmp_path, monkeypatch):
    ledger_path = tmp_path / "lineage.sqlite3"
    db = LineageLedger(ledger_path)
    db.register_family("EURUSD", "alpha", "B", SOURCE, version_evidence=EVIDENCE,
                       strategy_code="alpha", version_id="alpha:v1", freeze_fingerprints=FINGERPRINTS)
    settings = {"screen_v2": {"family_ledger": str(ledger_path)}, "holdout_log": str(tmp_path / "legacy.log")}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    monkeypatch.setattr(data_config, "path", lambda key: tmp_path / "legacy.log")
    monkeypatch.setattr("fx.backtest.segments._v2_strategy_metadata",
                        lambda _: {"family_id": "alpha", "freeze_version": 1})
    monkeypatch.setattr(v2_rules, "snapshot_for_submission", lambda: _rules(False))
    segs = {"holdout": ["2024-01-01", None]}
    assert check_run(segs, "2024-01-01", "2024-01-02", HoldoutPass("alpha"),
                     symbol="EURUSD", timeframe="M1") is True
    assert (tmp_path / "legacy.log").is_file()


def test_active_v2_blocks_unregistered_new_strategy_without_legacy_screen_record(tmp_path, monkeypatch):
    root = tmp_path / "project"
    strategy = root / "strategies" / "fresh"
    strategy.mkdir(parents=True)
    monkeypatch.setattr(data_config, "ROOT", root)
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {
        "family_ledger": str(tmp_path / "not-created.sqlite3")}, "holdout_log": str(tmp_path / "h.log")})
    monkeypatch.setattr(v2_rules, "snapshot_for_submission", lambda: _rules(True))
    monkeypatch.setattr("fx.backtest.segments._v2_strategy_metadata", lambda _: None)
    with pytest.raises(HoldoutError, match="metadata"):
        check_run({"holdout": ["2024-01-01", None]}, "2024-01-01", "2024-01-02",
                  HoldoutPass("fresh"), symbol="EURUSD", timeframe="M1")


def test_active_v2_preserves_exact_existing_legacy_five_gate_version(tmp_path, monkeypatch):
    root = tmp_path / "project"
    strategy_dir = root / "strategies" / "old_legacy"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "規則單.md").write_text("legacy sheet\n", encoding="utf-8")
    (strategy_dir / "strategy.py").write_text("legacy strategy\n", encoding="utf-8")
    from fx.stratgen.freeze import current_hashes
    sheet_hash, code_hash = current_hashes(strategy_dir)
    (strategy_dir / "篩選記錄.json").write_text(json.dumps({
        "code": "old_legacy", "symbol": "EURUSD", "version": 1,
        "sheet_sha256": sheet_hash, "code_sha256": code_hash, "passed": False,
        "gates": {str(i): {"status": "fail" if i == 1 else "not_reached"} for i in range(1, 6)}}),
        encoding="utf-8")
    monkeypatch.setattr(data_config, "ROOT", root)
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {
        "family_ledger": str(tmp_path / "not-created.sqlite3")}, "holdout_log": str(tmp_path / "h.log")})
    monkeypatch.setattr(data_config, "path", lambda _: tmp_path / "h.log")
    monkeypatch.setattr(v2_rules, "snapshot_for_submission", lambda: _rules(True))
    monkeypatch.setattr("fx.backtest.segments._v2_strategy_metadata", lambda _: None)
    assert check_run({"holdout": ["2024-01-01", None]}, "2024-01-01", "2024-01-02",
                     HoldoutPass("old_legacy"), symbol="EURUSD", timeframe="M1") is True
    assert (tmp_path / "h.log").is_file()


def test_active_family_requires_matching_durable_single_use_receipt(tmp_path, monkeypatch):
    ledger_path = tmp_path / "family.sqlite3"
    db = _registered(ledger_path, code="alpha", version_id="alpha:v1")
    enabled = _rules(True)
    reservation = db.reserve_holdout("EURUSD", "alpha", "alpha:v1", "holdout-job",
                                     "2024-01-01T00:00:00Z", "2026-11-19T00:00:00Z", enabled.as_dict())
    settings = {"screen_v2": {"family_ledger": str(ledger_path)}, "holdout_log": str(tmp_path / "holdout.log")}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    monkeypatch.setattr(data_config, "path", lambda key: tmp_path / "holdout.log")
    monkeypatch.setattr(v2_rules, "snapshot_for_submission", lambda: enabled)
    monkeypatch.setattr("fx.backtest.segments._v2_strategy_metadata",
                        lambda _: {"family_id": "alpha", "freeze_version": 1})
    segs = {"holdout": [reservation.start, reservation.end_exclusive]}
    with pytest.raises(HoldoutError, match="receipt"):
        check_run(segs, reservation.start, reservation.end_exclusive, HoldoutPass("alpha"),
                  symbol="EURUSD", timeframe="M1")
    receipt = HoldoutPass("alpha", family_id="alpha", version_id="alpha:v1",
                          reservation_id=reservation.reservation_id, ledger_path=ledger_path)
    assert check_run(segs, reservation.start, reservation.end_exclusive, receipt,
                     symbol="EURUSD", timeframe="M1") is True
    with pytest.raises(HoldoutError, match="receipt"):
        check_run(segs, reservation.start, reservation.end_exclusive, receipt,
                  symbol="EURUSD", timeframe="M1")
    assert LineageLedger(ledger_path).holdout_reservation(reservation.reservation_id)["status"] == "consumed"


def test_receipt_without_freeze_metadata_is_rejected(tmp_path, monkeypatch):
    ledger_path = tmp_path / "family.sqlite3"
    db = _registered(ledger_path, code="alpha", version_id="alpha:v1")
    enabled = _rules(True)
    reservation = db.reserve_holdout("EURUSD", "alpha", "alpha:v1", "holdout-job",
                                     "2024-01-01T00:00:00Z", "2026-11-19T00:00:00Z", enabled.as_dict())
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"family_ledger": str(ledger_path)}})
    monkeypatch.setattr("fx.backtest.segments._v2_strategy_metadata", lambda _: None)
    receipt = HoldoutPass("alpha", family_id="alpha", version_id="alpha:v1",
                          reservation_id=reservation.reservation_id, ledger_path=ledger_path)
    with pytest.raises(HoldoutError, match="metadata"):
        check_run({"holdout": [reservation.start, reservation.end_exclusive]},
                  reservation.start, reservation.end_exclusive, receipt,
                  symbol="EURUSD", timeframe="M1")


def test_inactive_ledger_identity_without_freeze_metadata_blocks_ordinary_holdout(tmp_path, monkeypatch):
    ledger_path = tmp_path / "family.sqlite3"
    _registered(ledger_path, code="alpha", version_id="alpha:v1")
    log_path = tmp_path / "holdout.log"
    monkeypatch.setattr(data_config, "settings", lambda: {
        "screen_v2": {"family_ledger": str(ledger_path)}, "holdout_log": str(log_path)})
    monkeypatch.setattr(data_config, "path", lambda key: log_path)
    monkeypatch.setattr(v2_rules, "snapshot_for_submission", lambda: _rules(False))
    monkeypatch.setattr("fx.backtest.segments._v2_strategy_metadata", lambda _: None)
    with pytest.raises(HoldoutError, match="metadata"):
        check_run({"holdout": ["2024-01-01", None]}, "2024-01-01", "2024-01-02",
                  HoldoutPass("alpha"), symbol="EURUSD", timeframe="M1")
    assert not log_path.exists()


def test_partial_receipt_with_inactive_v2_metadata_is_rejected(tmp_path, monkeypatch):
    ledger_path = tmp_path / "family.sqlite3"
    settings = {"screen_v2": {"family_ledger": str(ledger_path)}}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    monkeypatch.setattr("fx.backtest.segments._v2_strategy_metadata",
                        lambda _: {"family_id": "alpha", "freeze_version": 1})
    monkeypatch.setattr(v2_rules, "snapshot_for_submission", lambda: _rules(False))
    receipt = HoldoutPass("alpha", family_id="alpha")
    with pytest.raises(HoldoutError, match="receipt"):
        check_run({"holdout": ["2024-01-01", None]}, "2024-01-01", "2024-01-02", receipt,
                  symbol="EURUSD", timeframe="M1")


def test_execute_family_reserves_before_provider_and_fails_closed_on_provider_error(tmp_path):
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    rules = _rules(True)
    settings = {}
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
                     "strategy_code": "alpha_i01", "strategy_version": 1,
                     "first_round_floor_pips": 0.1, "shadow": {"shadow_closed_trades": 20}}
    provider_calls = []

    def qualify(*args, **kwargs):
        return qualification

    def provider(q, reservation, **kwargs):
        provider_calls.append(reservation.reservation_id)
        assert db.holdout_reservation(reservation.reservation_id)["status"] == "reserved"
        db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                           version_id="alpha_i01:v1", strategy_code="alpha_i01")
        return {"n_trades": 30, "expectancy_pips": 0.2, "cost_usd": {"total": 1.0}}

    report = _execute_family("alpha", "EURUSD", settings=settings, rules=rules, ledger=db,
                             ledger_path=ledger_path, audit_path=audit_path,
                             qualification_provider=qualify, holdout_provider=provider,
                             now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    assert report["event"] == "complete"
    assert report["holdout"]["minimum_trades"] == minimum_holdout_trades(
        rules.config, report["start"], report["end_exclusive"])
    assert len(provider_calls) == 1
    assert [json.loads(x)["event"] for x in audit_path.read_text().splitlines()] == ["reserved", "complete"]


def test_execute_family_exception_leaves_irrevocable_reservation(tmp_path):
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    rules = _rules(True)
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
                     "strategy_code": "alpha_i01", "strategy_version": 1,
                     "first_round_floor_pips": 0.1, "shadow": {}}
    def qualify(*args, **kwargs):
        return qualification
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic provider failure")
    with pytest.raises(RuntimeError, match="封閉家族"):
        _execute_family("alpha", "EURUSD", settings={}, rules=rules, ledger=db,
                        ledger_path=ledger_path, audit_path=audit_path,
                        qualification_provider=qualify, holdout_provider=fail,
                        now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    with db._connect() as conn:
        row = conn.execute("SELECT reservation_id,status FROM holdout_reservations").fetchone()
    assert row["status"] == "failed_closed"
    with pytest.raises(LineageError, match="already reserved"):
        db.reserve_holdout("EURUSD", "alpha", "alpha_i01:v1", "retry", "2024-01-01T00:00:00Z",
                           "2026-11-19T00:00:00Z", rules.as_dict())


def _alpha_qualification():
    return {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
            "strategy_code": "alpha_i01", "strategy_version": 1,
            "first_round_floor_pips": 0.1, "shadow": {}}


def test_transient_failure_before_holdout_read_releases_reservation_and_allows_retry(tmp_path):
    """Review 2026-12-06 #5: environment hiccups after reservation must not burn the holdout."""
    from fx.screen.v2_second_round import TransientSecondRoundError
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    rules = _rules(True)

    def git_timeout(*args, **kwargs):
        raise TimeoutError("git cat-file timed out after 8s")

    with pytest.raises(TransientSecondRoundError, match="已釋放"):
        _execute_family("alpha", "EURUSD", settings={}, rules=rules, ledger=db,
                        ledger_path=ledger_path, audit_path=audit_path,
                        qualification_provider=lambda *a, **k: _alpha_qualification(), holdout_provider=git_timeout,
                        now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdout_reservations").fetchone()[0] == 0
    released = db.holdout_releases("EURUSD", "alpha")
    assert len(released) == 1 and "TimeoutError" in released[0]["reason"]
    assert [json.loads(x)["event"] for x in audit_path.read_text().splitlines()] == ["reserved", "released_transient"]

    def provider(q, reservation, **kwargs):
        db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                           version_id="alpha_i01:v1", strategy_code="alpha_i01")
        return {"n_trades": 30, "expectancy_pips": 0.2}

    report = _execute_family("alpha", "EURUSD", settings={}, rules=rules, ledger=db,
                             ledger_path=ledger_path, audit_path=audit_path,
                             qualification_provider=lambda *a, **k: _alpha_qualification(), holdout_provider=provider,
                             now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    assert report["event"] == "complete"


def test_failure_after_holdout_consumption_still_closes_the_family(tmp_path):
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)

    def consumed_then_io_error(q, reservation, **kwargs):
        db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                           version_id="alpha_i01:v1", strategy_code="alpha_i01")
        raise OSError("disk hiccup after the holdout result exists")

    with pytest.raises(RuntimeError, match="封閉家族"):
        _execute_family("alpha", "EURUSD", settings={}, rules=_rules(True), ledger=db,
                        ledger_path=ledger_path, audit_path=audit_path,
                        qualification_provider=lambda *a, **k: _alpha_qualification(),
                        holdout_provider=consumed_then_io_error, now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    with db._connect() as conn:
        assert conn.execute("SELECT status FROM holdout_reservations").fetchone()["status"] == "failed_closed"
    assert db.holdout_releases("EURUSD", "alpha") == []


def test_identity_and_environment_preflight_runs_before_reservation(tmp_path):
    from fx.screen.v2_second_round import SecondRoundError
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    seen = []

    def preflight(q, settings):
        with db._connect() as conn:
            seen.append(conn.execute("SELECT COUNT(*) FROM holdout_reservations").fetchone()[0])
        raise SecondRoundError("策略凍結或依賴指紋在第二輪期間改變，家族已封閉")

    with pytest.raises(SecondRoundError):
        _execute_family("alpha", "EURUSD", settings={}, rules=_rules(True), ledger=db,
                        ledger_path=ledger_path, audit_path=audit_path,
                        qualification_provider=lambda *a, **k: _alpha_qualification(),
                        holdout_provider=lambda *a, **k: pytest.fail("must not run"),
                        now=datetime(2026, 11, 19, tzinfo=timezone.utc), preflight=preflight)
    assert seen == [0]
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdout_reservations").fetchone()[0] == 0
    assert not audit_path.exists()


def test_production_run_family_wires_the_preflight():
    import inspect
    from fx.screen import v2_second_round
    assert "preflight=_production_preflight" in inspect.getsource(v2_second_round.run_family)


def test_cot_coverage_gap_is_rejected_before_holdout_reservation(tmp_path, monkeypatch):
    from fx.data.cot_context import CotContextError
    from fx.data import cot_context
    from fx.inbox import cot_eligibility
    from fx.strategies import loader

    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    rules = _rules(True)
    binding = {"cot_live_feed_id": "a" * 64,
               "requirements": [{"id": "eur", "contract_code": "099741", "report_type": "legacy",
                   "category": "noncommercial", "series": "futures_only", "fields": ["net"]}]}
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
                     "strategy_code": "alpha_i01", "strategy_version": 1,
                     "first_round_floor_pips": 0.1, "shadow": {}, "cot_binding": binding}
    fake_store = type("IncompleteStore", (), {"_view": type("View", (), {"_report_date_index": {}})()})()
    monkeypatch.setattr(cot_eligibility, "verify_binding", lambda *_args: True)
    monkeypatch.setattr(cot_eligibility, "verify_source_binding", lambda *_args: True)
    monkeypatch.setattr(loader, "open_second_round_cot_store", lambda *_args, **_kwargs: fake_store)
    monkeypatch.setattr(loader, "load_class", lambda *_args, **_kwargs: object)
    from fx.data import cot_index
    html_path, receipt_path = tmp_path / "index.htm", tmp_path / "receipt.json"
    html_path.write_text("fixture index")
    receipt_path.write_text("fixture receipt")
    monkeypatch.setattr(cot_index, "capture_current_index", lambda *_args, **_kwargs: {
        "html_path": str(html_path), "receipt_path": str(receipt_path)})
    def index_proof(*_args, **kwargs):
        retrieved = kwargs["not_before_utc"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return {"schema": "fx-cot-index-proof-v1", "index_sha256": "a" * 64,
                "receipt_sha256": "b" * 64, "report_dates": ["2026-11-10"],
                "retrieved_at_utc": retrieved}
    monkeypatch.setattr(cot_index, "verify_current_index_proof", index_proof)
    import hashlib
    from fx.data.cot_context import _canonical_hash
    pages = [{"report_type": report_type, "series": series, "official_family": family,
              "report_date": "2026-11-10", "report_sha256": "c" * 64,
              "receipt_sha256": "d" * 64, "records": []}
             for report_type, series, family in (("legacy", "futures_only", "cme"),
                 ("legacy", "futures_only", "comex"), ("legacy", "combined", "cme"),
                 ("legacy", "combined", "comex"), ("tff", "futures_only", "financial"),
                 ("tff", "combined", "financial"), ("disaggregated", "futures_only", "other"),
                 ("disaggregated", "combined", "other"))]
    moving = {"schema": "fx-cot-moving-reports-proof-v1", "reports": pages}
    moving["proof_sha256"] = _canonical_hash(moving)
    monkeypatch.setattr(cot_index, "capture_current_reports", lambda *_args, **_kwargs: moving)
    monkeypatch.setattr(cot_index, "verify_current_reports_proof", lambda *_args, **_kwargs: moving)
    with pytest.raises(CotContextError, match="缺少官方報期日曆"):
        _execute_family("alpha", "EURUSD", settings={"screen_v2": {
                            "second_round_cot_extension_manifest_sha256":
                                "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"}}, rules=rules, ledger=db,
                        ledger_path=ledger_path, audit_path=audit_path,
                        qualification_provider=lambda *_args, **_kwargs: qualification,
                        holdout_provider=lambda *_args, **_kwargs: pytest.fail("must not run"),
                        now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdout_reservations").fetchone()[0] == 0
    assert not audit_path.exists()


def test_cot_second_round_requires_extension_pin_before_reservation(tmp_path, monkeypatch):
    from fx.inbox import cot_eligibility
    from fx.screen.v2_second_round import SecondRoundError

    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    rules = _rules(True)
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
        "strategy_code": "alpha_i01", "strategy_version": 1, "first_round_floor_pips": 0.1,
        "shadow": {}, "cot_binding": {"cot_data_manifest_sha256": "a" * 64,
            "requirements": [{"id": "eur", "contract_code": "099741", "report_type": "legacy",
                "category": "noncommercial", "series": "futures_only", "fields": ["net"]}]}}
    monkeypatch.setattr(cot_eligibility, "verify_binding", lambda *_args: True)
    monkeypatch.setattr(cot_eligibility, "verify_source_binding", lambda *_args: True)
    with pytest.raises(SecondRoundError, match="extension manifest pin"):
        _execute_family("alpha", "EURUSD", settings={"screen_v2": {}}, rules=rules, ledger=db,
            ledger_path=ledger_path, audit_path=audit_path,
            qualification_provider=lambda *_args, **_kwargs: qualification,
            holdout_provider=lambda *_args, **_kwargs: pytest.fail("must not run"),
            now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    with db._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdout_reservations").fetchone()[0] == 0
    assert not audit_path.exists()


def test_production_provider_reads_only_the_injected_fake_data_file(tmp_path, monkeypatch):
    # Provider integration check with a fake disk-backed M1 file and the real durable receipt guard.
    root = tmp_path / "project"
    strategy_dir = root / "strategies" / "alpha_i01"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "strategy.py").write_text(
        "DEFAULTS = {}\nclass Strategy:\n    def __init__(self): pass\n    def on_bar(self, ctx): return []\n", encoding="utf-8")
    sheet_hash, code_hash, deps_hash = "a" * 64, "b" * 64, "c" * 64
    (strategy_dir / "凍結.json").write_text(json.dumps({"current": {"version": 1,
        "sheet_sha256": sheet_hash, "code_sha256": code_hash, "deps": {"combined": deps_hash},
        "screen_v2": {"family_id": "alpha", "classification": "B"}}}), encoding="utf-8")
    data_dir = root / "data"
    fake_market_file = data_dir / "m1" / "EURUSD" / "2024.parquet"
    fake_market_file.parent.mkdir(parents=True)
    pd.DataFrame({"time": pd.to_datetime(["2024-01-01T00:00:00Z"], utc=True),
                  **{f"{side}_{f}": [1.1] for side in ("bid", "ask") for f in ("open", "high", "low", "close")}}
                 ).to_parquet(fake_market_file)
    ledger_path = tmp_path / "family.sqlite3"
    db = _registered(ledger_path, code="alpha_i01", version_id="alpha_i01:v1")
    enabled = _rules(True)
    reservation = db.reserve_holdout("EURUSD", "alpha", "alpha_i01:v1", "holdout-job",
                                     "2024-01-01T00:00:00Z", "2024-01-01T00:01:00Z", enabled.as_dict())
    monkeypatch.setattr(data_config, "ROOT", root)
    monkeypatch.setattr(data_config, "data_dir", lambda: data_dir)
    monkeypatch.setattr(data_config, "symbol", lambda symbol: {"pip_size": 0.0001, "contract_size": 100000})
    monkeypatch.setattr("fx.screen.v2_second_round.freeze_status",
                        lambda _: {"status": "frozen", "deps_changed": []})
    monkeypatch.setattr("fx.screen.v2_second_round._assert_current_candidate", lambda *args: None)
    monkeypatch.setattr("fx.screen.v2_second_round.read_freeze",
                        lambda _: {"current": {"version": 1, "sheet_sha256": sheet_hash,
                                                  "code_sha256": code_hash, "deps": {"combined": deps_hash},
                                                  "screen_v2": {"family_id": "alpha"}}})
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"family_ledger": str(ledger_path)},
        "backtest": {"warmup_days": 0, "initial_balance": 1000}, "screen": {"lots": 1.0},
        "segments": {"holdout": ["2024-01-01", None]}})

    def fake_read_m1(directory, symbol, years):
        assert fake_market_file.is_file()
        assert 2024 in years
        return pd.read_parquet(fake_market_file)
    monkeypatch.setattr("fx.data.store.read_m1", fake_read_m1)

    def fake_backtest(m1, strategy, **kwargs):
        assert len(m1) == 1
        assert kwargs["holdout"].reservation_id == reservation.reservation_id
        check_run(kwargs["segments"], kwargs["start"], kwargs["end"], kwargs["holdout"],
                  symbol="EURUSD", timeframe="M1")
        return SimpleNamespace(trades=[])
    monkeypatch.setattr("fx.backtest.run_backtest", fake_backtest)
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "strategy_code": "alpha_i01", "strategy_version": 1,
                     "first_round_record": {"timeframe": "M1"}, "sheet_sha256": sheet_hash,
                     "code_sha256": code_hash, "deps_sha256": deps_hash, "holdout_cost": _cost_pin()}
    qualification["first_round_record"]["round1"] = {
        "expectancy_lots": 1.0, "symbol_spec": {"pip_size": 0.0001, "contract_size": 100000,
            "lot_step": 0.01, "min_lot": 0.01, "quote_currency": "USD", "digits": 5,
            "pip_value_usd": 10.0}}
    result = _production_holdout_provider(qualification, reservation, settings={
        "backtest": {"warmup_days": 0, "initial_balance": 1000}, "screen": {"lots": 1.0},
        "segments": {"holdout": ["2024-01-01", None]}}, ledger_path=ledger_path)
    assert result["n_trades"] == 0
    assert db.holdout_reservation(reservation.reservation_id)["status"] == "consumed"


def test_reconcile_uses_journal_json_normalization_for_timestamp_ledgers(tmp_path, monkeypatch):
    from fx.shadow.execution import BAR_COLUMNS
    from fx.shadow.journal import Journal

    at = pd.Timestamp("2026-01-01T00:01:00Z")
    row = {name: 1.0 for name in BAR_COLUMNS}
    row.update(time=at - pd.Timedelta(minutes=1), recv_time=at,
               source="synthetic", backfill=False, ask_rule="synthetic")
    for name in ("ask_reference_sessions", "ask_provenance", "ask_reference_bucket",
                 "ask_observation_start_utc", "ask_observation_end_utc", "ask_profile_sha256"):
        row[name] = "synthetic"
    market = pd.DataFrame([row], columns=BAR_COLUMNS)
    journal = Journal(tmp_path / "journal")
    journal.create({"symbol": "EURUSD"}, b"synthetic strategy")
    trade = {"entry_time": at, "exit_time": at + pd.Timedelta(minutes=1)}
    state = {"as_of": at.isoformat(), "execution": {"last_bar": at}}
    journal.commit(market, state, {"trades": [trade], "orders": [], "rejects": []},
                   {"trades": 0, "orders": 0, "rejects": 0})
    saved = journal.read_snapshot(limit=-1, replay=True)

    class Execution:
        def advance(self, _):
            pass
        def ledgers(self):
            return {"trades": [trade], "orders": [], "rejects": []}
        def snapshot(self):
            return {"last_bar": at}

    monkeypatch.setattr("fx.shadow.runner._new_execution", lambda *_: Execution())
    monkeypatch.setattr("fx.shadow.runner._audit_skips", lambda *args: (0, 0))
    result = _reconcile_snapshot(journal, saved, ())
    assert result["passed"] is True
    assert result["checks"] == {"trades": True, "orders": True, "rejects": True,
                                 "state": True, "skips": True}


def test_production_provider_runs_real_engine_on_synthetic_disk_data(tmp_path, monkeypatch):
    root = tmp_path / "project"
    strategy_dir = root / "strategies" / "alpha_i01"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "strategy.py").write_text(
        "from fx.backtest.strategy import Open, Close\n"
        "DEFAULTS = {}\n"
        "class Strategy:\n"
        "    def on_bar(self, ctx):\n"
        "        if ctx.position is not None: return Close()\n"
        "        if ctx.closed_trades: return None\n"
        "        bars = ctx.bars('M1', 1)\n"
        "        if len(bars): return Open('long', stop=float(bars.bid_close.iloc[-1]) - 0.003)\n"
        "        return None\n", encoding="utf-8")
    spec = {"digits": 5, "pip_size": 0.0001, "contract_size": 100000,
            "pip_value_usd": 10.0, "quote_currency": "USD", "min_lot": 0.01, "lot_step": 0.01}
    sheet_hash, code_hash, deps_hash = "a" * 64, "b" * 64, "c" * 64
    (strategy_dir / "凍結.json").write_text(json.dumps({"current": {"version": 1,
        "sheet_sha256": sheet_hash, "code_sha256": code_hash, "deps": {"combined": deps_hash},
        "screen_v2": {"family_id": "alpha", "classification": "B"}}}), encoding="utf-8")
    data_dir = root / "data"
    market_file = data_dir / "m1" / "EURUSD" / "2024.parquet"
    market_file.parent.mkdir(parents=True)
    times = pd.date_range("2024-01-01T00:00:00Z", periods=10, freq="min")
    rows = []
    for i, time in enumerate(times):
        base = 1.1000 + i * 0.0001
        rows.append({"time": time, "bid_open": base, "bid_high": base + 0.00015,
                     "bid_low": base - 0.00005, "bid_close": base + 0.0001,
                     "ask_open": base + 0.00002, "ask_high": base + 0.00017,
                     "ask_low": base - 0.00003, "ask_close": base + 0.00012,
                     "volume": 1.0, "source": "synthetic"})
    pd.DataFrame(rows).to_parquet(market_file, index=False)

    ledger_path = tmp_path / "family.sqlite3"
    db = _registered(ledger_path, code="alpha_i01", version_id="alpha_i01:v1")
    enabled = _rules(True)
    reservation = db.reserve_holdout("EURUSD", "alpha", "alpha_i01:v1", "real-engine-holdout",
                                     "2024-01-01T00:00:00Z", "2024-01-01T00:10:00Z", enabled.as_dict())
    monkeypatch.setattr(data_config, "ROOT", root)
    monkeypatch.setattr(data_config, "data_dir", lambda: data_dir)
    monkeypatch.setattr("fx.screen.v2_second_round.freeze_status",
                        lambda _: {"status": "frozen", "deps_changed": []})
    monkeypatch.setattr("fx.screen.v2_second_round.read_freeze",
                        lambda _: {"current": {"version": 1, "sheet_sha256": sheet_hash,
                            "code_sha256": code_hash, "deps": {"combined": deps_hash},
                            "screen_v2": {"family_id": "alpha"}}})
    monkeypatch.setattr("fx.screen.v2_second_round._assert_current_candidate", lambda *args: None)
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"family_ledger": str(ledger_path)},
        "backtest": {"warmup_days": 0, "initial_balance": 1000},
        "segments": {"holdout": ["2024-01-01T00:00:00Z", None]}})
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "strategy_code": "alpha_i01",
        "strategy_version": 1, "first_round_record": {"timeframe": "M1", "round1": {
            "expectancy_lots": 1.0, "symbol_spec": spec}}, "sheet_sha256": sheet_hash,
        "code_sha256": code_hash, "deps_sha256": deps_hash, "rules_hash": enabled.config_sha256,
        "holdout_cost": _cost_pin()}
    result = _production_holdout_provider(qualification, reservation,
        settings={"backtest": {"warmup_days": 0, "initial_balance": 1000},
                  "segments": {"holdout": ["2024-01-01T00:00:00Z", None]}}, ledger_path=ledger_path)
    assert result["n_trades"] >= 1
    assert result["expectancy_pips"] is not None
    assert "lower_bound" in result["bootstrap"]          # 第二輪下界證據：同一次讀取順帶算出（或記下算不出的原因）
    assert db.holdout_reservation(reservation.reservation_id)["status"] == "consumed"


def test_tracker_treats_a_released_reservation_as_retriable():
    import importlib.util
    script = Path(__file__).parents[1] / "scripts/track_main_batch_second_round.py"
    spec = importlib.util.spec_from_file_location("second_round_tracker_release", script)
    tracker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tracker)
    events = [{"event": "reserved"}, {"event": "released_transient"}]
    assert tracker._audit_state(events, {"holdout_reservation": None}) == (None, None)
    events.append({"event": "reserved"})
    assert tracker._audit_state(events, {"holdout_reservation": {"status": "reserved"}})[0] == \
        "reserved_no_terminal_audit"


# ── 2026-12-16：第二輪在影子之前；結論由 v2_holdout_status 讀出 ─────────────────
def test_completed_second_round_is_read_back_as_passed_and_failed_as_not(tmp_path):
    """寫入端（_execute_family）與讀取端（second_round_verdict）同一份帳本＋審計：通過 ⟹ 掛載資格的 holdout 鍵。"""
    from fx.screen.v2_holdout_status import second_round_verdict
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    settings = {"screen_v2": {"family_ledger": str(ledger_path), "second_round_audit": str(audit_path)}}
    db = _registered(ledger_path)
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
                     "strategy_code": "alpha_i01", "strategy_version": 1,
                     "first_round_floor_pips": 0.1, "shadow": None}      # 沒有影子也能進第二輪
    assert second_round_verdict("alpha_i01", 1, settings=settings)["state"] == "none"

    def provider(q, reservation, **kwargs):
        db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                           version_id="alpha_i01:v1", strategy_code="alpha_i01")
        return {"n_trades": 30, "expectancy_pips": 0.2, "cost_usd": {"total": 1.0}}

    _execute_family("alpha", "EURUSD", settings={}, rules=_rules(True), ledger=db, ledger_path=ledger_path,
                    audit_path=audit_path, qualification_provider=lambda *a, **k: qualification,
                    holdout_provider=provider, now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    v = second_round_verdict("alpha_i01", 1, settings=settings)
    assert v["passed"] and v["n_trades"] == 30

    other_ledger, other_audit = tmp_path / "f2.sqlite3", tmp_path / "a2.jsonl"
    db2 = _registered(other_ledger)

    def losing(q, reservation, **kwargs):
        db2.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                            version_id="alpha_i01:v1", strategy_code="alpha_i01")
        return {"n_trades": 30, "expectancy_pips": -0.2}

    with pytest.raises(Exception, match="每筆期望必須為正"):
        _execute_family("alpha", "EURUSD", settings={}, rules=_rules(True), ledger=db2, ledger_path=other_ledger,
                        audit_path=other_audit, qualification_provider=lambda *a, **k: qualification,
                        holdout_provider=losing, now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    v = second_round_verdict("alpha_i01", 1, settings={"screen_v2": {"family_ledger": str(other_ledger),
                                                                      "second_round_audit": str(other_audit)}})
    assert not v["passed"] and v["state"] == "failed"


def test_production_qualification_no_longer_reads_shadow_ledgers(tmp_path, monkeypatch):
    """第二輪資格只看凍結的首輪記錄與家族帳本：影子帳本一條都不讀。"""
    from fx.screen import legacy_review, v2_correlation
    from fx.screen import v2_second_round as sr
    from fx.shadow import runner

    rules = _rules(True)
    db = LineageLedger(tmp_path / "family.sqlite3")
    db.register_family("EURUSD", "alpha", "B", SOURCE, version_evidence=EVIDENCE, strategy_code="alpha_i01",
                       version_id="alpha_i01:v1", freeze_fingerprints=FINGERPRINTS)
    db.reserve_first_round("EURUSD", "alpha", "alpha_i01:v1", "screen-request", FINGERPRINTS, rules)
    current = {"version": 1, "sheet_sha256": H1, "code_sha256": H2, "deps": {"combined": "d" * 64}}
    record = {"passed": True, "first_round_passed": True, "ruleset_id": rules.ruleset_id,
              "rules_hash": rules.config_sha256, "version": 1, "sheet_sha256": H1, "code_sha256": H2,
              "lineage": {"family_id": "alpha"}, "symbol": "EURUSD", "screened_at": "2026-11-01T00:00:00Z",
              "round1": {"iid_lower_bound": 0.3, "moving_block_lower_bound": 0.2, "lower_bound": 0.2}}
    monkeypatch.setattr(sr, "read_freeze", lambda d: {"current": current})
    monkeypatch.setattr(sr, "freeze_status", lambda d: {"status": "frozen", "deps_changed": []})
    monkeypatch.setattr(sr, "_safe_json", lambda p: record)
    monkeypatch.setattr(legacy_review, "screen_metadata", lambda d, c: {"family_id": "alpha"})
    monkeypatch.setattr(v2_correlation, "is_current_candidate", lambda *a, **k: (True, "ok"))

    def no_shadow(*a, **k):
        raise AssertionError("第二輪不該讀影子帳本")
    monkeypatch.setattr(runner, "journals", no_shadow)
    monkeypatch.setattr(runner, "journal_root", no_shadow)
    q = sr._production_qualification("EURUSD", "alpha", ledger=db, settings={}, rules=rules,
                                     now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    assert q["strategy_code"] == "alpha_i01" and q["shadow"] is None and q["first_round_floor_pips"] == 0.2


def _shadow_env(monkeypatch, trades, *, start="2026-08-01T00:00:00Z", as_of="2026-11-18T00:00:00Z",
                reconcile=True, pnl=5.0):
    from fx.screen import v2_second_round as sr
    from fx.shadow import runner
    current = {"version": 1, "sheet_sha256": H1, "code_sha256": H2, "deps": {"combined": "d" * 64}}
    cfg = {"strategy": "alpha_i01", "version": 1, "symbol": "EURUSD", "sheet_sha256": H1, "code_sha256": H2,
           "deps_sha256": "d" * 64, "start": start, "source": "demo"}
    snap = {"config": cfg, "status": {"as_of": as_of},
            "trades": [{"entry_time": f"2026-09-{i + 1:02d}T00:00:00Z", "exit_time": f"2026-09-{i + 1:02d}T05:00:00Z",
                        "pnl_usd": pnl} for i in range(trades)]}
    journal = SimpleNamespace(directory=Path("pipe-alpha"), read_snapshot=lambda **k: snap)
    monkeypatch.setattr(runner, "journals", lambda root: [journal])
    monkeypatch.setattr(runner, "journal_root", lambda settings: Path("unused"))
    reconciled = []
    monkeypatch.setattr(sr, "_reconcile_snapshot", lambda j, s, c: reconciled.append(1) or {
        "passed": reconcile, "checks": {"trades": reconcile}, "snapshot_sha256": "e" * 64})
    record = {"screened_at": "2026-07-01T00:00:00Z",
              "round1": {"expectancy_lots": 0.1, "symbol_spec": {"pip_size": 0.0001, "contract_size": 100000}}}
    return sr, current, record, reconciled


@pytest.mark.parametrize("kw, ok", [
    ({"trades": 20}, True),
    ({"trades": 19}, False),                                             # 筆數不足
    ({"trades": 25, "start": "2026-09-01T00:00:00Z"}, False),             # 加入未滿 3 個月
    ({"trades": 25, "reconcile": False}, False),                          # 對帳不過
    ({"trades": 25, "pnl": 0.5}, False),                                  # 期望值低於首輪下界
    ({"trades": 25, "start": "2026-06-01T00:00:00Z"}, False),             # 加入早於首輪篩選（歷史，不算）
])
def test_shadow_qualification_thresholds_match_the_second_round_config(monkeypatch, kw, ok):
    sr, current, record, reconciled = _shadow_env(monkeypatch, **kw)
    cfg = v2_rules.load_rules().config
    assert cfg["second_round"]["shadow"]["minimum_calendar_months"] == 3
    assert cfg["second_round"]["shadow"]["minimum_closed_trades"] == 20
    proof = sr._shadow_proof("alpha_i01", 1, "EURUSD", current, record, 1.0, settings={}, rules_config=cfg,
                             now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    assert (proof is not None) is ok
    if ok:
        assert proof["shadow_pipeline"] == "pipe-alpha" and proof["shadow_closed_trades"] == 20
    if kw.get("trades", 0) < 20 or "start" in kw or "pnl" in kw:
        assert reconciled == []                                           # 便宜的條件先擋，不做重放對帳


def test_shadow_qualification_wrapper_needs_a_current_two_round_record(monkeypatch):
    sr, current, record, _ = _shadow_env(monkeypatch, trades=20)
    full = {**record, "ruleset_id": "two_round_v2", "passed": True, "first_round_passed": True, "version": 1,
            "sheet_sha256": H1, "code_sha256": H2, "symbol": "EURUSD",
            "round1": {**record["round1"], "iid_lower_bound": 1.0, "moving_block_lower_bound": 1.0, "lower_bound": 1.0}}
    monkeypatch.setattr(sr, "read_freeze", lambda d: {"current": current})
    monkeypatch.setattr(sr, "freeze_status", lambda d: {"status": "frozen", "deps_changed": []})
    now = datetime(2026, 11, 19, tzinfo=timezone.utc)
    monkeypatch.setattr(sr, "_safe_json", lambda p: full)
    out = sr.shadow_qualification("alpha_i01", settings={}, now=now)
    assert out["passed"] and out["proof"]["version"] == 1
    for bad in ({"ruleset_id": "legacy_five_gate_v1"}, {"first_round_passed": False}, {"version": 2}):
        monkeypatch.setattr(sr, "_safe_json", lambda p, b=bad: {**full, **b})
        assert not sr.shadow_qualification("alpha_i01", settings={}, now=now)["passed"]


def _boot_trades(values):
    base = datetime(2024, 1, 2, tzinfo=timezone.utc)
    from datetime import timedelta
    return [{"entry_time": (base + timedelta(hours=6 * i)).isoformat(),
             "exit_time": (base + timedelta(hours=6 * i + 3)).isoformat(), "trade_id": i} for i in range(len(values))]


def test_holdout_bootstrap_records_lower_bound_with_fixed_method():
    from fx.screen.v2_second_round import holdout_bootstrap
    values = [1.0, 2.0, -0.5, 1.5, 0.8, 2.2, -0.2, 1.1, 0.9, 1.4] * 3
    a = holdout_bootstrap(_boot_trades(values), values)
    b = holdout_bootstrap(_boot_trades(values), values)
    assert a["confidence"] == 0.95 and a["replicates"] == 10_000 and a["seed"] == 20261118
    assert a["lower_bound"] == min(a["iid_lower_bound"], a["moving_block_lower_bound"])
    assert a["lower_bound"] < sum(values) / len(values)
    assert a == b and len(a["sample_sha256"]) == 64                 # 固定種子：可重算、可核對樣本


def test_holdout_bootstrap_failure_is_recorded_not_raised():
    from fx.screen.v2_second_round import holdout_bootstrap
    out = holdout_bootstrap([{"entry_time": "bad", "exit_time": "bad"}], [1.0])
    assert out["lower_bound"] is None and out["error"]


def test_execute_family_keeps_bootstrap_evidence_without_changing_verdict(tmp_path):
    ledger_path, audit_path = tmp_path / "family.sqlite3", tmp_path / "audit.jsonl"
    db = _registered(ledger_path)
    rules = _rules(True)
    qualification = {"symbol": "EURUSD", "family_id": "alpha", "version_id": "alpha_i01:v1",
                     "strategy_code": "alpha_i01", "strategy_version": 1,
                     "first_round_floor_pips": 0.1, "shadow": None}

    def provider(q, reservation, **kwargs):
        db.consume_holdout(reservation.reservation_id, symbol="EURUSD", family_id="alpha",
                           version_id="alpha_i01:v1", strategy_code="alpha_i01")
        # 下界為負也不改第二輪結論（通過標準仍是筆數與均值為正）
        return {"n_trades": 30, "expectancy_pips": 0.2, "bootstrap": {"lower_bound": -0.3, "seed": 20261118}}

    report = _execute_family("alpha", "EURUSD", settings={}, rules=rules, ledger=db,
                             ledger_path=ledger_path, audit_path=audit_path,
                             qualification_provider=lambda *a, **k: qualification, holdout_provider=provider,
                             now=datetime(2026, 11, 19, tzinfo=timezone.utc))
    assert report["event"] == "complete" and report["holdout"]["passed"] is True
    assert report["holdout"]["bootstrap"]["lower_bound"] == -0.3
    last = json.loads(audit_path.read_text().splitlines()[-1])
    assert last["holdout"]["bootstrap"]["lower_bound"] == -0.3
