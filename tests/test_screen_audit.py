import copy
import json
from pathlib import Path

import pytest

from fx.screen.audit import (CAPTURE_SCHEMA, canonical_json_bytes, compare_captures,
                             make_trade_audit, validate_trade_audit)


FIXTURE = Path(__file__).parent / "fixtures" / "screen_audit_minimal.json"


def _captures():
    trade = json.loads(FIXTURE.read_text(encoding="utf-8"))["trade"]
    audit = make_trade_audit([trade])
    gates = {"A1": {"status": "fail", "n_trades": 1, "threshold_trades": 30,
                     "bootstrap": {"iid_lower_bound": -1.0, "moving_block_lower_bound": -1.0}},
             "A2": {"status": "not_reached"}, "A3": {"status": "not_reached"},
             "A4": {"status": "not_reached"}}
    out = {}
    for role in ("before", "after", "home"):
        out[role] = {"schema": CAPTURE_SCHEMA, "role": role,
                     "captured_at": f"2026-11-19T00:00:0{len(out)}Z",
                     "identity": {"code": "yt_itvdvr1ojxg_b435_i01", "version": 1,
                                  "symbol": "XAUUSD", "timeframe": "D1", "ruleset_id": "two_round_v2",
                                  "family_n": 1, "system_sha256": "s" * 64},
                     "run_specs": {"development_baseline": {"start": "2015-01-01T00:00:00Z",
                                                                "end": "2024-01-01T00:00:00Z",
                                                                "params": {"fast": 10}}},
                     "market_files": {"mode": "market_cache_only", "files": [{"year": 2020,
                                       "sha256": "a" * 64, "size_bytes": 128}]},
                     "runs": {"development_baseline": {"result": {"n_decisions": 42,
                                       "n_rejects": 0, "seconds": len(out) + 1},
                                       "trade_audit": copy.deepcopy(audit),
                                       "remote_evidence": ({"worker_id": "home-worker", "market_cache_only": True,
                                           "m1_bytes_uploaded": 0, "m1_objects_uploaded": 0,
                                           "market_files": [{"year": 2020, "sha256": "a" * 64}],
                                           "source": "coordinator_transport_accounting",
                                           "manifest_sha256": "m" * 64, "result_sha256": "r" * 64,
                                           "raw_envelope_sha256": "r" * 64}
                                           if role == "home" else None),
                                       "raw_result_envelope": ({"path": "synthetic-envelope.json",
                                           "sha256": "r" * 64, "manifest_sha256": "m" * 64,
                                           "result_sha256": "r" * 64} if role == "home" else None)}},
                     "gates": copy.deepcopy(gates), "score_summary": {"round1": {"family_n": 1}}}
    return out


def test_full_trade_hash_is_stable_and_keeps_prices_stops_and_partials():
    trade = json.loads(FIXTURE.read_text(encoding="utf-8"))["trade"]
    first = make_trade_audit([trade])
    second = make_trade_audit([dict(reversed(list(trade.items())))])
    assert first == second
    assert first["canonical_trades"][0]["entry_price"] == 1576.25
    assert first["canonical_trades"][0]["initial_stop"] == 1550.0
    assert first["canonical_trades"][0]["partial_exits"] == []
    assert validate_trade_audit(first) is first


def test_compact_trade_record_is_rejected_as_incomplete_evidence():
    compact = {"entry_time": "2020-02-04T00:00:00Z", "exit_time": "2020-02-08T00:00:00Z",
               "direction": "long", "lots": 0.1, "pnl_pips": 6.25, "pnl_usd": 6.25,
               "exit_reason": "signal_close", "n_partials": 0}
    with pytest.raises(ValueError, match="missing fields"):
        make_trade_audit([compact])


def test_three_way_compare_ignores_run_local_timing_but_compares_every_gate():
    captures = _captures()
    report = compare_captures(captures)
    assert report["all_match"] is True
    captures["home"]["gates"]["A1"]["bootstrap"]["iid_lower_bound"] = -0.9
    report = compare_captures(captures)
    assert report["all_match"] is False
    assert "gates" in report["differences"]["home"]


def test_three_way_compare_detects_partial_exit_or_market_hash_change():
    captures = _captures()
    captures["home"]["runs"]["development_baseline"]["trade_audit"]["canonical_trades"][0]["stop"] = 1559.5
    with pytest.raises(ValueError, match="digest or canonical form"):
        compare_captures(captures)
    captures = _captures()
    captures["home"]["market_files"]["files"][0]["sha256"] = "b" * 64
    captures["home"]["runs"]["development_baseline"]["remote_evidence"]["market_files"][0]["sha256"] = "b" * 64
    report = compare_captures(captures)
    assert report["all_match"] is False
    assert "market_files" in report["differences"]["home"]


def test_canonical_json_rejects_non_finite_numbers():
    with pytest.raises(ValueError):
        canonical_json_bytes({"value": float("nan")})
