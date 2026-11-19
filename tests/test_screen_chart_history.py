from __future__ import annotations

import pytest

from fx.screen.chart_history import ChartUnavailable, _aggregate, _record_period


def test_chart_aggregates_same_second_to_unique_points_and_keeps_all_trades():
    period = {"id": "tune", "label": "調參段", "start": "2023-12-31T00:00:00Z",
              "end_exclusive": "2024-01-01T00:00:00Z"}
    trades = [
        {"entry_time": "2023-12-31T01:00:00Z", "exit_time": "2023-12-31T02:00:00.1Z",
         "direction": "long", "lots": 1, "pnl_pips": 2, "pnl_usd": 20, "exit_reason": "take_profit"},
        {"entry_time": "2023-12-31T01:30:00Z", "exit_time": "2023-12-31T02:00:00.9Z",
         "direction": "short", "lots": 1, "pnl_pips": -1, "pnl_usd": -10, "exit_reason": "stop_loss"},
    ]
    data = _aggregate(trades, 1000, period)
    assert data["summary"]["n_trades"] == 2
    assert data["summary"]["final_balance"] == 1010
    assert len(data["equity"]) == len(data["drawdown"]) == 2
    assert data["equity"][0] == {"time": period["start"], "equity_usd": 1000.0}
    assert data["equity"][-1]["time"] == data["drawdown"][-1]["time"]
    assert data["drawdown"][-1]["drawdown_pct"] == pytest.approx(0.009803921569)
    assert data["monthly"] == [{"period": "2023-12", "pnl_usd": 10, "trades": 2}]


def test_end_of_data_at_exclusive_2024_boundary_is_attributed_to_2023():
    period = {"id": "development", "label": "開發段", "start": "2015-01-01T00:00:00Z",
              "end_exclusive": "2024-01-01T00:00:00Z"}
    trade = {"entry_time": "2023-12-31T23:59:00Z", "exit_time": "2024-01-01T00:00:00Z",
             "direction": "long", "lots": 1, "pnl_pips": 1, "pnl_usd": 10,
             "exit_reason": "end_of_data"}
    data = _aggregate([trade], 1000, period)
    assert data["trades"][0]["exit_time"].startswith("2023-12-31T23:59:59")
    assert data["equity"][0]["time"] < period["end_exclusive"]
    assert data["monthly"][-1]["period"] == "2023-12"
    assert data["yearly"][-1]["period"] == "2023"


def test_period_classifier_rejects_future_ranges_and_v2_class_mismatch():
    base = {"ruleset_id": "two_round_v2", "lineage": {"classification": "A"},
            "ranges": {"development": ["2015-01-01", "2024-01-01"]}}
    assert _record_period(base)[0] == "development"
    bad = {**base, "ranges": {"development": ["2015-01-01", "2024-01-02"]}}
    with pytest.raises(ChartUnavailable):
        _record_period(bad)
    bad_kind = {**base, "lineage": {"classification": "B"}}
    with pytest.raises(ChartUnavailable):
        _record_period(bad_kind)


def test_cached_trade_outside_pre_2024_span_is_rejected_before_metrics():
    from fx.screen.chart_history import _check_trade_interval
    start = __import__("pandas").Timestamp("2015-01-01T00:00:00Z")
    end = __import__("pandas").Timestamp("2024-01-01T00:00:00Z")
    future = {"entry_time": "2024-01-01T00:00:00Z", "exit_time": "2024-01-01T01:00:00Z",
              "exit_reason": "take_profit"}
    with pytest.raises(ChartUnavailable, match="拒絕計算"):
        _check_trade_interval([future], start, end)


def test_empty_trade_history_still_has_initial_balance_and_zero_drawdown():
    period = {"id": "tune", "label": "調參段", "start": "2015-01-01T00:00:00Z",
              "end_exclusive": "2021-01-01T00:00:00Z"}
    data = _aggregate([], 2500, period)
    assert data["equity"] == [{"time": period["start"], "equity_usd": 2500.0}]
    assert data["drawdown"] == [{"time": period["start"], "drawdown_usd": 0.0, "drawdown_pct": 0.0}]
    assert data["summary"]["final_balance"] == 2500
    assert len(data["monthly"]) == 72
    assert data["monthly"][0] == {"period": "2015-01", "pnl_usd": 0.0, "trades": 0}
    assert data["monthly"][-1] == {"period": "2020-12", "pnl_usd": 0.0, "trades": 0}
    assert data["yearly"] == [{"period": str(year), "pnl_usd": 0.0, "trades": 0}
                              for year in range(2015, 2021)]


def test_aggregate_pads_only_months_and_years_inside_authorized_period():
    period = {"id": "tune", "label": "調參段", "start": "2023-11-15T00:00:00Z",
              "end_exclusive": "2024-01-01T00:00:00Z"}
    trade = {"entry_time": "2023-12-01T00:00:00Z", "exit_time": "2023-12-02T00:00:00Z",
             "direction": "long", "lots": 1, "pnl_pips": 1, "pnl_usd": 10}
    data = _aggregate([trade], 1000, period)
    assert data["monthly"] == [
        {"period": "2023-11", "pnl_usd": 0.0, "trades": 0},
        {"period": "2023-12", "pnl_usd": 10.0, "trades": 1},
    ]
    assert data["yearly"] == [{"period": "2023", "pnl_usd": 10.0, "trades": 1}]


