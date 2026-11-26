import json
from types import SimpleNamespace
import pytest

from fx.backtest.compare_basis import derive_comparison_basis, compare_bases
from fx.web.api import ApiError, App, compare_runs, list_runs, run_detail
from fx.web.server import Handler


def complete(**overrides):
    p = {
        "start": "2020-01-01", "end": "2021-01-01", "segment": None, "holdout": False,
        "data_fingerprint": {"scheme": "v1", "sha256": "abc", "rows": 99}, "symbol": "EURUSD",
        "timeframe": "H1", "warmup_from": "2019-12-20", "day_boundary": "UTC",
        "cost_model": "fixed", "spread_source": "fixed", "spread_pips": 1.2,
        "spread_floor_enabled": False, "spread_floor_pips": None, "slippage_pips": 0,
        "commission_usd_per_lot": 0, "trade_through_pips": 0, "sizing": "fixed",
        "lots": 1, "risk_pct": None, "initial_balance": 10000, "deps_sha256": "dep",
        "pnl_units": ["USD", "pips"], "strategy_key": "one", "entrypoint": "cli",
        "strategy_freeze": {"status": "frozen", "code_sha256": "x"},
    }
    p.update(overrides)
    return p


def test_basis_explicit_null_zero_costs_and_non_decisive_provenance():
    a = derive_comparison_basis(complete(), {"net_pnl_usd": 2, "expectancy_pips": 1})
    b = derive_comparison_basis(complete(strategy_key="two", entrypoint="web", strategy_freeze={"code_sha256": "y"}),
               {"net_pnl_usd": 2, "expectancy_pips": 1})
    result = compare_bases([a, b])
    assert not result["missing_fields"] and not result["mismatched_fields"]
    assert a["fields"]["segment"] is None
    assert a["fields"]["commission_usd_per_lot"] == 0
    assert a["provenance"]["entrypoint"] == "cli"


@pytest.mark.parametrize("field,left,right", [
    ("commission_usd_per_lot", 1, 0), ("trade_through_pips", 0.1, 0),
    ("spread_floor_pips", 0.5, 1.0),
])
def test_enabled_cost_differences_are_mismatches(field, left, right):
    left_values = {field: left}
    right_values = {field: right}
    if field != "spread_floor_pips":
        left_values.update(spread_floor_pips=0.5)
        right_values.update(spread_floor_pips=0.5)
    a = derive_comparison_basis(complete(cost_model="data", spread_source="data", spread_floor_enabled=True,
                                         **left_values))
    b = derive_comparison_basis(complete(cost_model="data", spread_source="data", spread_floor_enabled=True,
                                         **right_values))
    result = compare_bases([a, b])
    assert result["status"] == "mismatch" and result["comparable"] is False
    assert result["ui"] == {"rank": False, "deltas": False, "overlay_default": False}
    assert field in {x["field"] for x in result["mismatched_fields"]}


def test_floor_on_off_and_data_unknown_floor_are_not_equivalent():
    enabled = derive_comparison_basis(complete(cost_model="data", spread_source="data",
                                               spread_floor_enabled=True, spread_floor_pips=0.5))
    disabled = derive_comparison_basis(complete(cost_model="data", spread_source="data",
                                                spread_floor_enabled=False, spread_floor_pips=None))
    result = compare_bases([enabled, disabled])
    assert result["status"] == "mismatch"
    assert "spread_floor_enabled" in {x["field"] for x in result["mismatched_fields"]}
    unknown = derive_comparison_basis({k: v for k, v in complete(cost_model="data", spread_source="data").items()
                                       if k not in ("spread_floor_enabled", "spread_floor_pips")})
    unknown_result = compare_bases([unknown, disabled])
    assert unknown_result["status"] == "reference_only"
    assert unknown_result["ui"] == {"rank": False, "deltas": False, "overlay_default": False}


def test_missing_cost_is_not_recorded_zero_and_missing_is_independent_of_mismatch():
    missing = derive_comparison_basis({k: v for k, v in complete().items() if k != "commission_usd_per_lot"})
    zero = derive_comparison_basis(complete())
    assert "commission_usd_per_lot" in missing["missing"]
    result = compare_bases([missing, zero])
    assert result["status"] == "reference_only"
    assert result["missing_fields"][0]["missing_run_indices"] == [0]
    assert not result["mismatched_fields"]
    assert result["ui"] == {"rank": False, "deltas": False, "overlay_default": False}
    high = derive_comparison_basis(complete(commission_usd_per_lot=5))
    high_result = compare_bases([missing, zero, high])
    assert "commission_usd_per_lot" in {x["field"] for x in high_result["mismatched_fields"]}


def test_api_detail_list_compare_and_validation(tmp_path):
    runs, data = tmp_path / "runs", tmp_path / "data"
    runs.mkdir(); data.mkdir()
    for i, pnl in ((1, 10), (2, 4)):
        d = runs / f"run{i}"; d.mkdir()
        p = complete()
        # Every comparison input is persisted; run identity and strategy provenance differ safely.
        p.update(run_id=d.name, strategy_key=f"strategy{i}", entrypoint=f"entry{i}")
        (d / "params.json").write_text(json.dumps(p), encoding="utf-8")
        (d / "summary.json").write_text(json.dumps({"net_pnl_usd": pnl, "expectancy_pips": 1}), encoding="utf-8")
        (d / "trades.json").write_text("[]", encoding="utf-8")
    app = App(runs, data, {"tune": ("2019-01-01", "2020-01-01"), "validate": ("2020-01-01", "2021-01-01"), "holdout": ("2021-01-01", None)}, {}, {})
    assert "comparison_basis" in run_detail(app, "run1")[1]
    assert len(list_runs(app)[1]["runs"]) == 2
    code, body = compare_runs(app, "run1,run2")
    assert code == 200 and body["status"] == "aligned" and body["ui"]["overlay_default"]
    assert body["ui"] == {"rank": True, "deltas": True, "overlay_default": True}
    handler = object.__new__(Handler)
    handler.server = SimpleNamespace(app=app, jobs=None)
    route_code, route_body = handler._api("GET", "/api/compare", {"ids": "run1,run2"})
    assert route_code == 200 and route_body["run_ids"] == ["run1", "run2"]
    for bad_ids in ("run1", "run1,run1", "run1,run2,unknown,run3,run4"):
        with pytest.raises(ApiError):
            compare_runs(app, bad_ids)


def test_missing_and_zero_are_aligned_only_when_both_zero_are_recorded():
    a, b = derive_comparison_basis(complete()), derive_comparison_basis(complete())
    assert compare_bases([a, b])["status"] == "aligned"
    absent = derive_comparison_basis({k: v for k, v in complete().items() if k != "trade_through_pips"})
    result = compare_bases([absent, b])
    assert result["status"] == "reference_only"


def test_invalid_values_and_partial_summary_evidence_remain_missing():
    p = complete(holdout=0, spread_floor_enabled=True, spread_floor_pips="0.5",
                 data_fingerprint={}, deps_sha256="", commission_usd_per_lot=10**10000,
                 cost_model="fixed", spread_source="fixed")
    p.pop("pnl_units")
    basis = derive_comparison_basis(p, {"net_pnl_usd": 1})
    assert {"holdout", "spread_floor_enabled", "spread_floor_pips", "data_fingerprint", "deps_sha256",
            "pnl_units", "commission_usd_per_lot"} <= set(basis["missing"])


def test_nanosecond_distinct_instants_remain_distinct():
    a = derive_comparison_basis(complete(start="2020-01-01T00:00:00.000000001Z"))
    b = derive_comparison_basis(complete(start="2020-01-01T00:00:00.000000002Z"))
    result = compare_bases([a, b])
    assert result["status"] == "mismatch"
    assert "start" in {x["field"] for x in result["mismatched_fields"]}
