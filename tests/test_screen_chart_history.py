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
    assert data["monthly"] == [{"period": "2023-12", "pnl_usd": 10, "pnl_pips": 1, "trades": 2}]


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


def test_revision2_class_a_chart_uses_tuning_segment():
    from fx.screen.chart_history import _choose_period
    from fx.screen.v2_rules import load_rules
    rec = {"ruleset_id": "two_round_v2", "lineage": {"classification": "A"},
           "ranges": {"tune": ["2015-01-01T00:00:00+00:00", "2021-01-01T00:00:00+00:00"],
                      "validate": ["2021-01-01T00:00:00+00:00", "2024-01-01T00:00:00+00:00"]}}
    period_id, label, (start, end), kind = _record_period(rec)
    assert (period_id, label, kind) == ("tune", "調參段", "A")
    assert end.isoformat().startswith("2021-01-01")
    rules = load_rules().as_dict()
    snapshot = {"rules": {**rules, "mode": "v2"}, "legacy": {"config": {}, "segments": {}}}
    chosen = _choose_period(rec, snapshot)
    assert chosen[:3] == ("tune", "調參段", (start, end))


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
    assert data["monthly"][0] == {"period": "2015-01", "pnl_usd": 0.0, "pnl_pips": 0.0, "trades": 0}
    assert data["monthly"][-1] == {"period": "2020-12", "pnl_usd": 0.0, "pnl_pips": 0.0, "trades": 0}
    assert data["yearly"] == [{"period": str(year), "pnl_usd": 0.0, "pnl_pips": 0.0, "trades": 0}
                              for year in range(2015, 2021)]


def test_aggregate_pads_only_months_and_years_inside_authorized_period():
    period = {"id": "tune", "label": "調參段", "start": "2023-11-15T00:00:00Z",
              "end_exclusive": "2024-01-01T00:00:00Z"}
    trade = {"entry_time": "2023-12-01T00:00:00Z", "exit_time": "2023-12-02T00:00:00Z",
             "direction": "long", "lots": 1, "pnl_pips": 1, "pnl_usd": 10}
    data = _aggregate([trade], 1000, period)
    assert data["monthly"] == [
        {"period": "2023-11", "pnl_usd": 0.0, "pnl_pips": 0.0, "trades": 0},
        {"period": "2023-12", "pnl_usd": 10.0, "pnl_pips": 1.0, "trades": 1},
    ]
    assert data["yearly"] == [{"period": "2023", "pnl_usd": 10.0, "pnl_pips": 1.0, "trades": 1}]


def test_chart_replay_compat_receipt_is_bound_to_freeze_interval_market_and_trades(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from fx.screen import chart_compat
    from fx.screen.audit import make_trade_audit

    data_dir = tmp_path / "data"
    market = data_dir / "m1" / "EURUSD" / "2023.parquet"
    market.parent.mkdir(parents=True)
    market.write_bytes(b"verified market fixture")
    freeze_path = tmp_path / "凍結.json"
    freeze_path.write_bytes(b'{"freeze":"fixed"}\n')
    spec = SimpleNamespace(data_dir=str(data_dir), symbol="EURUSD", warmup_days=365,
                           start="2023-01-01T00:00:00Z", end="2024-01-01T00:00:00Z")
    spec.data_years = lambda: [2022, 2023]
    period = {"id": "development", "start": "2023-01-01T00:00:00Z",
              "end_exclusive": "2024-01-01T00:00:00Z"}
    full_trade = {"entry_time": "2023-01-01T00:00:00Z", "exit_time": "2023-01-02T00:00:00Z",
                  "direction": "long", "lots": 1.0, "pnl_pips": 2.0, "pnl_usd": 20.0,
                  "exit_reason": "take_profit", "entry_price": 1.0, "exit_price": 1.2,
                  "initial_stop": 0.8, "stop": 1.0, "partial_exits": []}
    audit = make_trade_audit([full_trade])
    record = {"version": 1, "code_sha256": "a" * 64, "sheet_sha256": "b" * 64,
              "system_sha256": {"combined": "c" * 64}}
    entry = chart_compat.make_entry(code="fixture", record=record, period=period,
                                    freeze_path=freeze_path, spec=spec,
                                    old_system_sha256="c" * 64, new_system_sha256="d" * 64,
                                    baseline_trade_audit=audit)
    assert entry["market_files"][0] == {"year": 2022, "status": "missing", "sha256": None}
    manifest = chart_compat.make_manifest([entry])
    compat_path = tmp_path / "compat.json"
    compat_path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    monkeypatch.setattr(chart_compat, "PINNED_MANIFEST_SHA256", manifest["manifest_sha256"])
    app = SimpleNamespace(chart_compat_path=compat_path)
    target = SimpleNamespace()
    receipt = chart_compat.replay_receipt(app, "fixture", record, target, period,
                                          freeze_path, spec, "d" * 64)
    assert receipt == entry
    assert chart_compat.verify_replay({"trade_audit": audit}, receipt)

    market.write_bytes(b"different market bytes")
    assert chart_compat.replay_receipt(app, "fixture", record, target, period,
                                       freeze_path, spec, "d" * 64) is None

    assert not chart_compat.verify_replay(
        {"trade_audit": make_trade_audit([{**full_trade, "pnl_usd": 21.0}])}, receipt)


def test_chart_compat_rejects_spec_or_market_year_crossing_2024_before_read(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest
    from fx.screen.chart_compat import _market_files, make_entry

    data = tmp_path / "data"
    modern = data / "m1" / "EURUSD" / "2024.parquet"
    modern.parent.mkdir(parents=True)
    modern.write_bytes(b"must never be read")
    old_market = data / "m1" / "EURUSD" / "2023.parquet"
    old_market.write_bytes(b"also must not be read before validating all requested years")
    spec = SimpleNamespace(data_dir=str(data), symbol="EURUSD", warmup_days=0,
                           start="2023-01-01T00:00:00Z", end="2024-01-02T00:00:00Z",
                           data_years=lambda: [2023, 2024])
    from pathlib import Path
    def unexpected_read(_self):
        raise AssertionError("market data was read before rejecting the interval")
    with monkeypatch.context() as patcher:
        patcher.setattr(Path, "read_bytes", unexpected_read)
        with pytest.raises(ValueError, match="cannot read market data"):
            _market_files(spec)

    period = {"id": "development", "start": "2023-01-01T00:00:00Z",
              "end_exclusive": "2024-01-01T00:00:00Z"}
    freeze = tmp_path / "freeze.json"
    freeze.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="exactly match"):
        make_entry(code="x", record={}, period=period, freeze_path=freeze, spec=spec,
                   old_system_sha256="a" * 64, new_system_sha256="b" * 64,
                   baseline_trade_audit={"trades": []})

    spec.end = "2024-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="capped before 2024"):
        _market_files(spec)


def test_chart_loads_pinned_legacy_archive_only_for_exact_record_and_market(tmp_path, monkeypatch):
    import hashlib
    import json
    from types import SimpleNamespace
    import pandas as pd
    from fx.data import config
    from fx.screen import chart_compat, chart_trade_archive, chart_history

    code = "archive_probe"
    data_dir = tmp_path / "data"
    market = data_dir / "m1" / "EURUSD" / "2023.parquet"
    market.parent.mkdir(parents=True)
    market.write_bytes(b"verified synthetic M1")
    freeze_path = tmp_path / "freeze.json"
    freeze_path.write_bytes(b'{"frozen":true}\n')
    record_path = tmp_path / "record.json"
    record = {"version": 1, "code_sha256": "a" * 64, "sheet_sha256": "b" * 64,
              "system_sha256": {"combined": "c" * 64},
              "round1": {"expectancy_lots": 1.0}}
    record_path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    period = {"id": "tune", "label": "調參段", "start": "2023-01-01T00:00:00Z",
              "end_exclusive": "2024-01-01T00:00:00Z"}
    trade = {"entry_time": "2023-01-03T10:00:00Z", "exit_time": "2023-01-03T11:00:00Z",
             "direction": "long", "lots": 1.0, "size_factor": 1.0,
             "pnl_pips": 2.0, "pnl_usd": 20.0, "n_partials": 0,
             "exit_reason": "take_profit"}
    spec = SimpleNamespace(data_dir=str(data_dir), symbol="EURUSD", warmup_days=0,
                           start=period["start"], end=period["end_exclusive"], data_years=lambda: [2023])
    receipt = chart_compat.make_entry(code=code, record=record, period=period,
        freeze_path=freeze_path, spec=spec, old_system_sha256="c" * 64,
        new_system_sha256="d" * 64, baseline_trade_audit={"trades": [trade]})
    compat = chart_compat.make_manifest([receipt])
    compat_path = tmp_path / "compat.json"
    compat_path.write_text(json.dumps(compat, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    blob, _ = chart_trade_archive.make_trade_blob([trade], receipt)
    archive_entry = chart_trade_archive.make_archive_entry(receipt,
        record_sha256=hashlib.sha256(record_path.read_bytes()).hexdigest(),
        source_cache_sha256="e" * 64, source_spec_sha256="f" * 64,
        artifact=f"trades/{code}.json", artifact_sha256=hashlib.sha256(blob).hexdigest(),
        lots=1.0, initial_balance=2500.0)
    source_manifest_raw = json.dumps(compat, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    archive = chart_trade_archive.make_archive_manifest(compat["manifest_sha256"], [archive_entry],
        source_manifest_raw=source_manifest_raw)
    chart_trade_archive.publish_archive(data_dir / "reports" / "screen-chart-trades", archive,
        {f"trades/{code}.json": blob,
         chart_trade_archive.SOURCE_COMPATIBILITY_ARTIFACT: source_manifest_raw})
    monkeypatch.setattr(chart_compat, "PINNED_MANIFEST_SHA256", compat["manifest_sha256"])
    monkeypatch.setattr(chart_trade_archive, "PINNED_ARCHIVE_MANIFEST_SHA256", archive["manifest_sha256"])
    monkeypatch.setattr(chart_trade_archive, "PINNED_COMPATIBILITY_MANIFEST_SHA256", compat["manifest_sha256"])
    monkeypatch.setattr(config, "data_dir", lambda: data_dir)
    app = SimpleNamespace(chart_compat_path=compat_path, data_dir=data_dir)
    target = SimpleNamespace(symbol="EURUSD")
    found = chart_history._find_archived_trades(app, code, record, target, period,
        freeze_path, record_path, "d" * 64)
    assert found is not None
    _, rows, initial, lots = found
    assert rows == chart_compat.canonical_compact_trades([trade])
    assert initial == 2500.0 and lots == 1.0

    market.write_bytes(b"market changed")
    assert chart_history._find_archived_trades(app, code, record, target, period,
        freeze_path, record_path, "d" * 64) is None
