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


def test_recorded_daily_zero_net_weekday_matches_offsetting_trades():
    from fx.screen.chart_history import _metrics_match

    trades = [
        {"exit_time": "2015-10-29T10:00:00Z", "exit_reason": "take_profit", "pnl_usd": 0.01,
         "pnl_pips": 1.0, "size_factor": 1.0, "n_partials": 0},
        {"exit_time": "2015-10-29T11:00:00Z", "exit_reason": "stop_loss", "pnl_usd": -0.01,
         "pnl_pips": -1.0, "size_factor": 1.0, "n_partials": 0},
        {"exit_time": "2015-10-30T10:00:00Z", "exit_reason": "take_profit", "pnl_usd": -0.01,
         "pnl_pips": -1.0, "size_factor": 1.0, "n_partials": 0},
    ]
    record = {"gates": {}, "round1": {}, "correlation_series": {"start": "2015-10-28T00:00:00Z",
        "end_exclusive": "2015-11-02T00:00:00Z", "daily": {
            "2015-10-28T00:00:00+00:00": 0.0,
            "2015-10-29T00:00:00+00:00": 0.0,
            "2015-10-30T00:00:00+00:00": -1.0,
            "2015-11-02T00:00:00+00:00": 0.0,
        }}}
    assert _metrics_match(record, {"trades": trades}, {"pip_size": 0.01, "contract_size": 1}, 1.0)


def test_daily_series_is_normalized_once_per_day_not_once_per_trade(monkeypatch):
    import pandas as pd
    import fx.screen.chart_history as chart_history

    dates = pd.bdate_range("2015-01-01", periods=1200, tz="UTC")
    daily = {day.isoformat(): 0.0 for day in dates}
    daily[dates[10].isoformat()] = 5.0
    trades = [{"exit_time": dates[10].isoformat(), "exit_reason": "take_profit", "pnl_usd": 0.05,
               "pnl_pips": 5.0, "size_factor": 1.0, "n_partials": 0}]
    record = {"gates": {}, "round1": {}, "correlation_series": {
        "start": dates[0].isoformat(), "end_exclusive": (dates[-1] + pd.Timedelta(days=1)).isoformat(),
        "daily": daily}}
    count = 0
    original = chart_history._utc
    def counted(value):
        nonlocal count
        count += 1
        return original(value)
    monkeypatch.setattr(chart_history, "_utc", counted)
    assert chart_history._metrics_match(record, {"trades": trades},
                                        {"pip_size": 0.01, "contract_size": 1}, 1.0)
    assert count < len(daily) + 20


def test_cache_header_index_can_refresh_an_early_negative_hit(tmp_path):
    import json
    from fx.screen.chart_history import _cache_paths_by_code
    root = tmp_path / "screen-cache"
    root.mkdir()
    assert _cache_paths_by_code(root, "fresh_code") == ()
    candidate = root / "fresh.json"
    candidate.write_text(json.dumps({"spec": {"code": "fresh_code", "code_dir": "fresh_code",
        "start": "2023-01-01T00:00:00Z", "end": "2024-01-01T00:00:00Z", "warmup_days": 0}}))
    assert _cache_paths_by_code(root, "fresh_code") == ()
    assert _cache_paths_by_code(root, "fresh_code", force_refresh=True) == (candidate,)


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


