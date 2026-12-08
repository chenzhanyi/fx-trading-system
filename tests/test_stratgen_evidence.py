import hashlib
import json

import numpy as np
import pandas as pd
import pytest

from fx.backtest.gate import Gate
from fx.backtest.costs import CostModel, Sizing
from fx.stratgen.evidence import OHLC_COLUMNS, build_platform_sizing_context, write_ohlc_evidence


def _m1(rows=30):
    times = pd.date_range("2020-01-01", periods=rows, freq="min", tz="UTC")
    data = {"time": times, "volume": np.arange(rows, dtype=float) + 1,
            "source": np.full(rows, "archive", dtype=object)}
    for i, name in enumerate(OHLC_COLUMNS):
        data[name] = np.arange(rows, dtype=float) + i
    return pd.DataFrame(data)


def test_evidence_writes_raw_and_resampled_ohlc_with_cutoff(tmp_path):
    path = tmp_path / "sample.npz"
    frame = _m1().drop(index=[0, 17, 29]).reset_index(drop=True)
    npz, manifest_path = write_ohlc_evidence(
        frame, path, symbol="EURUSD", tuning_start="2020-01-01T00:00Z",
        tuning_end="2020-02-01T00:00Z", warmup_start="2019-12-01T00:00Z",
        cutoff_exclusive="2020-01-01T00:30Z", timeframes=("M15",),
    )
    manifest = json.loads(manifest_path.read_text())
    expected = Gate(frame)._table("M15")[0]
    expected = expected[pd.to_datetime(expected["close_time"], utc=True) <= pd.Timestamp("2020-01-01T00:30Z")]
    with np.load(npz, allow_pickle=False) as z:
        assert z["time"].dtype == np.int64
        assert len(z["time"]) == len(frame)
        assert len(z["M15_close_time"]) == len(expected)
        for i, col in enumerate(("open_time", "close_time")):
            key = f"M15_{col}"
            assert np.array_equal(z[key], pd.to_datetime(expected[col], utc=True).dt.tz_localize(None).to_numpy("datetime64[ns]").astype(np.int64))
        for col in OHLC_COLUMNS:
            assert np.array_equal(z[f"M15_{col}"], expected[col].to_numpy())
            assert np.array_equal(z[col], frame[col].to_numpy())
        assert np.array_equal(z["volume"], frame["volume"].to_numpy())
        assert np.array_equal(z["M15_volume"], expected["volume"].to_numpy())
        assert np.array_equal(z["source"], frame["source"].to_numpy(dtype=str))
        assert np.array_equal(z["M15_source"], expected["source"].to_numpy(dtype=str))
        assert not any("pnl" in key or "trade" in key or "indicator" in key for key in z.files)
    assert manifest["rows_by_timeframe"] == {"M1": len(frame), "M15": len(expected)}
    assert manifest["columns_by_timeframe"]["M1"][-2:] == ["volume", "source"]
    assert manifest["columns_by_timeframe"]["M15"][-2:] == ["M15_volume", "M15_source"]
    assert manifest["volume_contract"]["available"] is True
    assert manifest["volume_contract"]["source_values"] == ["archive"]
    assert "quote count" in manifest["volume_contract"]["oanda_semantics"]
    assert "Level 2" in manifest["volume_contract"]["limitations"]
    assert "partial edge bars are preserved" in manifest["higher_timeframe_gap_policy"]
    assert manifest["sha256"] == hashlib.sha256(npz.read_bytes()).hexdigest()
    assert manifest["size_bytes"] == npz.stat().st_size


def test_manifest_distinguishes_requested_warmup_from_actual_source_start_and_partial_d1(tmp_path):
    frame = _m1(30)
    frame["time"] = pd.date_range("2020-01-02T00:07Z", periods=30, freq="min")
    npz, manifest_path = write_ohlc_evidence(
        frame, tmp_path / "bounds.npz", symbol="EURUSD", tuning_start="2020-01-02T00:00Z",
        tuning_end="2020-02-01T00:00Z", warmup_start="2020-01-02T00:00Z",
        cutoff_exclusive="2020-01-03T00:00Z", timeframes=("D1",),
    )
    manifest = json.loads(manifest_path.read_text())
    bounds = manifest["timeframe_bounds"]
    assert manifest["warmup_start"] == "2020-01-02T00:00:00+00:00"
    assert bounds["M1"]["first_open_time"] == "2020-01-02T00:07:00+00:00"
    assert bounds["M1"]["first_bar_crosses_warmup"] is False
    assert bounds["D1"]["first_open_time"] == "2020-01-01T22:00:00+00:00"
    assert bounds["D1"]["first_close_time"] == "2020-01-02T22:00:00+00:00"
    assert bounds["D1"]["first_bar_crosses_warmup"] is True
    assert pd.Timestamp(bounds["D1"]["first_open_time"]) < pd.Timestamp(manifest["tuning_start"])
    assert pd.Timestamp(bounds["D1"]["first_close_time"]) > pd.Timestamp(manifest["tuning_start"])
    assert bounds["D1"]["rows"] == manifest["rows_by_timeframe"]["D1"]
    assert "not a claim" in manifest["warmup_contract"]
    assert "upstream verify.py clips supplied M1 rows" in manifest["warmup_contract"]
    assert "because upstream M1 rows were clipped at warmup_start" in manifest["warmup_contract"]
    assert "open_time >= tuning_start" in manifest["time_contract"]["decision_window"]
    assert "history only" in manifest["time_contract"]["decision_window"]
    with np.load(npz, allow_pickle=False) as archive:
        assert archive["time"][0] == pd.Timestamp("2020-01-02T00:07Z").value
        assert archive["volume"][0] == frame["volume"].iloc[0]
        assert archive["source"][0] == "archive"
        assert archive["D1_open_time"][0] < pd.Timestamp(manifest["warmup_start"]).value
        assert archive["D1_close_time"][0] > pd.Timestamp(manifest["warmup_start"]).value


def test_manifest_time_contract_states_platform_dst_boundary_and_not_strategy_clock(tmp_path):
    frame = _m1(2)
    frame["time"] = pd.to_datetime(["2020-03-08T20:59Z", "2020-03-08T21:00Z"], utc=True)
    npz, manifest_path = write_ohlc_evidence(
        frame, tmp_path / "dst.npz", symbol="EURUSD", tuning_start="2020-03-08T20:00Z",
        tuning_end="2020-04-01T00:00Z", warmup_start="2020-03-08T20:00Z",
        cutoff_exclusive="2020-03-10T00:00Z", timeframes=("D1",),
    )
    manifest = json.loads(manifest_path.read_text())
    with np.load(npz, allow_pickle=False) as archive:
        assert archive["D1_open_time"].tolist() == [
            pd.Timestamp("2020-03-07T22:00Z").value,
            pd.Timestamp("2020-03-08T21:00Z").value,
        ]
        assert archive["D1_close_time"].tolist() == [
            pd.Timestamp("2020-03-08T21:00Z").value,
            pd.Timestamp("2020-03-09T21:00Z").value,
        ]
    contract = manifest["time_contract"]
    assert "America/New_York" in contract["higher_timeframes"]
    assert "strategy-specific" in contract["strategy_clock"]
    assert contract["decision_availability"] == "A timeframe bar may be used only when its close_time <= decision_time."


def test_manifest_empty_timeframe_bounds_are_explicit(tmp_path):
    frame = _m1(2)
    npz, manifest_path = write_ohlc_evidence(
        frame, tmp_path / "empty.npz", symbol="EURUSD", tuning_start="2020-01-01T00:00Z",
        tuning_end="2020-02-01T00:00Z", warmup_start="2019-12-01T00:00Z",
        cutoff_exclusive="2019-12-31T00:00Z", timeframes=("D1",),
    )
    manifest = json.loads(manifest_path.read_text())
    assert manifest["rows_by_timeframe"] == {"M1": 0, "D1": 0}
    for tf in ("M1", "D1"):
        assert manifest["timeframe_bounds"][tf] == {
            "rows": 0,
            "first_open_time": None,
            "first_close_time": None,
            "last_open_time": None,
            "last_close_time": None,
            "first_bar_crosses_warmup": False,
        }
    assert manifest["last_m1_open_time"] is None
    assert manifest["cutoff_contract"]["cutoff_minus_last_m1_close_seconds"] is None
    with np.load(npz, allow_pickle=False) as archive:
        assert archive["time"].size == archive["D1_open_time"].size == 0


@pytest.mark.parametrize(("reason", "cutoff", "gap"), [
    ("stop", "2020-01-01T00:30Z", 0.0),             # 普通出場：截止 = 出場那根的收盤 = 最後一根收盤
    ("end_of_data", "2020-01-01T00:31Z", 60.0),     # 數據結束強平：出場時刻已是最後一根收盤，截止再晚一分鐘
])
def test_manifest_states_last_m1_bar_and_cutoff_contract(tmp_path, reason, cutoff, gap):
    frame = _m1()                                   # 最後一根 M1 開盤 00:29，收盤 00:30
    npz, manifest_path = write_ohlc_evidence(
        frame, tmp_path / "s.npz", symbol="EURUSD", tuning_start="2020-01-01T00:00Z",
        tuning_end="2020-02-01T00:00Z", warmup_start="2019-12-01T00:00Z",
        cutoff_exclusive=cutoff, last_exit_reason=reason,
    )
    m = json.loads(manifest_path.read_text())
    with np.load(npz, allow_pickle=False) as z:
        assert len(z["time"]) == len(frame)          # 兩種截止下附件的行完全相同
        assert pd.Timestamp(int(z["time"][-1]), tz="UTC") == pd.Timestamp(m["last_m1_open_time"])
    assert m["last_m1_open_time"] == "2020-01-01T00:29:00+00:00"
    assert m["last_m1_close_time"] == "2020-01-01T00:30:00+00:00"
    c = m["cutoff_contract"]
    assert c["data_end_forced_exit"] is (reason == "end_of_data") and c["last_sampled_exit_reason"] == reason
    assert c["cutoff_minus_last_m1_close_seconds"] == gap
    assert "do not assert last_m1_open_time + 1 minute == cutoff_exclusive" in c["note"]


def test_evidence_refuses_to_silently_omit_rows_over_size_limit(tmp_path):
    path = tmp_path / "sample.npz"
    with pytest.raises(ValueError, match="refusing to truncate"):
        write_ohlc_evidence(
            _m1(), path, symbol="EURUSD", tuning_start="2020-01-01T00:00Z",
            tuning_end="2020-02-01T00:00Z", warmup_start="2019-12-01T00:00Z",
            cutoff_exclusive="2020-01-01T00:30Z", max_bytes=1,
        )
    assert not path.exists()


def test_volume_and_source_are_optional_and_mixed_source_is_explicit(tmp_path):
    frame = _m1(30)
    frame.loc[10:, "source"] = "oanda"
    path, manifest_path = write_ohlc_evidence(
        frame, tmp_path / "mixed.npz", symbol="EURUSD", tuning_start="2020-01-01T00:00Z",
        tuning_end="2020-02-01T00:00Z", warmup_start="2019-12-01T00:00Z",
        cutoff_exclusive="2020-01-01T00:30Z", timeframes=("M15",))
    manifest = json.loads(manifest_path.read_text())
    with np.load(path, allow_pickle=False) as archive:
        assert archive["M15_source"].tolist() == ["mixed", "oanda"]
        assert archive["M15_volume"].tolist() == [sum(range(1, 16)), sum(range(16, 31))]
    assert manifest["volume_contract"]["source_values"] == ["archive", "oanda"]

    no_volume = frame.drop(columns=["volume", "source"])
    path, manifest_path = write_ohlc_evidence(
        no_volume, tmp_path / "no-volume.npz", symbol="EURUSD", tuning_start="2020-01-01T00:00Z",
        tuning_end="2020-02-01T00:00Z", warmup_start="2019-12-01T00:00Z",
        cutoff_exclusive="2020-01-01T00:30Z", timeframes=("M15",))
    manifest = json.loads(manifest_path.read_text())
    with np.load(path, allow_pickle=False) as archive:
        assert "volume" not in archive.files and "M15_volume" not in archive.files
        assert "source" not in archive.files and "M15_source" not in archive.files
    assert manifest["volume_contract"]["available"] is False
    assert "volume" not in manifest["columns_by_timeframe"]["M1"]


def test_platform_sizing_context_rebuilds_balance_and_base_lots_with_partial_exit():
    spec = {"quote_currency": "USD", "pip_size": 0.01, "contract_size": 1000,
            "min_lot": 0.1, "lot_step": 0.1, "digits": 2}
    trades = [
        {"trade_id": 1, "entry_time": "2020-01-01T00:01Z", "exit_time": "2020-01-01T00:03Z",
         "entry_price": 100.0, "initial_stop": 99.5, "size_factor": 1.5, "lots": 0.3,
         "pnl_usd": 50.0,
         "partial_exits": [{"time": "2020-01-01T00:02Z", "pnl_usd": 20.0}]},
        {"trade_id": 2, "entry_time": "2020-01-01T00:04Z", "exit_time": "2020-01-01T00:05Z",
         "entry_price": 105.0, "initial_stop": 104.5, "size_factor": 0.5, "lots": 0.1,
         "pnl_usd": -10.0, "direction": "short", "exit_reason": "stop"},
    ]
    context = build_platform_sizing_context(
        trades, trades, spec=spec, cost=CostModel("data", None, 0.2),
        sizing=Sizing("risk", 0.1, 1.0), initial_balance=10_000.0,
        start_time="2020-01-01T00:00Z", cutoff_time="2020-01-01T00:06Z",
    )
    first, second = context["sampled_entries"]
    assert first["balance_before_entry"] == 10_000.0
    assert first["base_lots"] == 0.2 and first["size_factor"] == 1.5
    assert second["balance_before_entry"] == 10_050.0  # partial 20 plus residual 30, no P&L fields exported
    assert second["base_lots"] == 0.2 and second["size_factor"] == 0.5
    assert context["sizing"] == {"mode": "risk", "lots": 0.1, "risk_pct": 1.0}
    assert context["cost_model"] == {"mode": "data", "spread_pips": None, "slippage_pips": 0.2}
    assert all("lots" not in row and "pnl" not in row for row in context["sampled_entries"])
    assert [row[3] for row in context["balance_timeline"]] == ["initial", "partial", "final", "final"]
    assert context["trade_entries"][1] == [2, pd.Timestamp("2020-01-01T00:04Z").value, 10_050.0, "short", "stop"]
    assert context["trade_entries"][0][3:] == [None, None]          # 引擎記錄沒有方向／出場原因時留 null
    # Event at the candidate's M1 open is intrabar/current-bar and unavailable to its opening sizing.
    t_ns = pd.Timestamp("2020-01-01T00:03Z").value
    prior_events = [e for e in context["balance_timeline"] if e[0] < t_ns]
    assert prior_events[-1][4] == 10_020.0
    assert context["balance_timeline"][-1][0] < context["cutoff_exclusive"]
    assert "same-bar intrabar settlement" in context["balance_lookup_rule"]
    assert not any("pnl" in key.lower() for key in context)


def test_platform_context_manifest_stays_below_validator_cap_at_bb_scale():
    base = pd.Timestamp("2020-01-01T00:00Z")
    trades = []
    for i in range(1, 2457):
        entry = base + pd.Timedelta(minutes=(i - 1) * 3)
        partials = ([{"time": entry + pd.Timedelta(minutes=1), "pnl_usd": 1.0}] if i <= 1284 else [])
        trades.append({"trade_id": i, "entry_time": entry, "exit_time": entry + pd.Timedelta(minutes=2),
                       "entry_price": 100.0, "initial_stop": 99.5, "size_factor": 1.0, "lots": 0.2,
                       "pnl_usd": 2.0, "partial_exits": partials})
    spec = {"quote_currency": "USD", "pip_size": 0.01, "contract_size": 1000,
            "min_lot": 0.1, "lot_step": 0.1, "digits": 2}
    context = build_platform_sizing_context(
        trades, trades[:5], spec=spec, cost=CostModel("data", None, 0.0),
        sizing=Sizing("risk", 0.1, 1.0), initial_balance=10_000.0,
        start_time=base, cutoff_time=base + pd.Timedelta(minutes=2457 * 3),
    )
    manifest = json.dumps({"platform_context": context}, ensure_ascii=False, indent=2) + "\n"
    assert len(manifest.encode("utf-8")) < 1024 * 1024
    assert len(context["trade_entries"]) == 2456
    assert sum(row[3] == "partial" for row in context["balance_timeline"]) == 1284


def test_sample_exports_applied_costs_in_manifest_and_markdown(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fx.data import config
    from fx.stratgen.sample import sample
    from screen_util import make_strategy

    strategy_dir = make_strategy(tmp_path, "cost_audit")
    original_settings = config.settings()
    settings = json.loads(json.dumps(original_settings))
    settings["backtest"]["commission_usd_per_lot"] = 4.25
    settings["backtest"]["trade_through_pips"] = 1.5
    monkeypatch.setattr(config, "settings", lambda: settings)

    times = pd.date_range("2023-12-01", "2024-01-05", freq="min", tz="UTC", inclusive="left")
    mid = 1.1 + np.arange(len(times)) * 1e-8
    frame = pd.DataFrame({"time": times, "volume": 1.0})
    for side, delta in (("bid", -0.00001), ("ask", 0.00001)):
        for part in ("open", "high", "low", "close"):
            frame[f"{side}_{part}"] = mid + delta
    spec = {"quote_currency": "USD", "pip_size": 0.0001, "contract_size": 100_000,
            "min_lot": 0.01, "lot_step": 0.01, "digits": 5}
    segments = {"tune": ["2024-01-01", "2024-02-01"],
                "validate": ["2024-02-01", "2024-03-01"], "holdout": ["2100-01-01", None]}
    lint_report = SimpleNamespace(errors=[], has_code=True, version=1)
    path = sample(strategy_dir, 1, "2024-01-02", "2024-01-05", m1=frame,
                  segments=segments, spec=spec, lint_report=lint_report,
                  out_dir=tmp_path / "reports")
    markdown = path.read_text(encoding="utf-8")
    manifest = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    context = manifest["platform_context"]
    assert context["cost_model"]["commission_usd_per_lot"] == 4.25
    assert context["cost_model"]["trade_through_pips"] == 1.5
    applied = context["applied_trade_through"]
    assert applied == {"trade_through_pips": 1.5, "comparison": "trade_through",
                       "offset_price": spec["pip_size"] * 1.5, "epsilon_price": spec["pip_size"] * 1e-6}
    assert f"穿價點數 | {applied['trade_through_pips']} 點（pip） |" in markdown
    assert "platform_context.applied_trade_through.trade_through_pips" in markdown
    assert f"epsilon = pip_size × 1e-6 = {applied['epsilon_price']!r}" in markdown
    assert f"offset = pip_size × 穿價點數 = {applied['offset_price']!r}" in markdown
    assert context["trade_through_contract"]["threshold"] == \
        "upper(level) = level + offset − epsilon; lower(level) = level − offset + epsilon"
    assert "往返佣金 | 4.25 USD / 手" in markdown
    assert "穿價點數 | 1.5 點（pip）" in markdown
    assert "offset = pip_size × 穿價點數" in markdown
    assert "上界(level) = level + offset − epsilon" in markdown
    assert "止盈多單 bid_high >= 上界(target)" in markdown
    assert "ask_open / ask_low <= 下界(limit_price)" in markdown

    fallback_spec = {**spec, "digits": None}
    fallback_path = sample(strategy_dir, 1, "2024-01-02", "2024-01-05", m1=frame,
                           segments=segments, spec=fallback_spec, lint_report=lint_report,
                           out_dir=tmp_path / "fallback-precision-report")
    fallback_markdown = fallback_path.read_text(encoding="utf-8")
    assert "未設定（表格顯示默認 5 位）" in fallback_markdown
    assert "epsilon = pip_size × 1e-6" in fallback_markdown
    assert "止盈多單 bid_high >= 上界(target)" in fallback_markdown

    zero_path = sample(strategy_dir, 1, "2024-01-02T00:00Z", "2024-01-02T00:30Z", m1=frame,
                       segments=segments, spec=spec, lint_report=lint_report,
                       out_dir=tmp_path / "zero-trade-report")
    zero_markdown = zero_path.read_text(encoding="utf-8")
    assert "全區間成交 0 筆" in zero_markdown
    assert "往返佣金 | 4.25 USD / 手" in zero_markdown
    assert "穿價點數 | 1.5 點（pip）" in zero_markdown
    assert not zero_path.with_suffix(".json").exists()

    settings["backtest"]["trade_through_pips"] = 0.0
    touch_path = sample(strategy_dir, 1, "2024-01-02", "2024-01-05", m1=frame,
                        segments=segments, spec=spec, lint_report=lint_report,
                        out_dir=tmp_path / "touch-report")
    touch_text = touch_path.read_text(encoding="utf-8")
    touch = json.loads(touch_path.with_suffix(".json").read_text())["platform_context"]["applied_trade_through"]
    assert touch == {"trade_through_pips": 0.0, "comparison": "touch", "offset_price": 0.0, "epsilon_price": 0.0}
    assert f"穿價點數 | {touch['trade_through_pips']} 點（pip） |" in touch_text
    assert "platform_context.applied_trade_through.trade_through_pips" in touch_text
    assert "觸價比較，價格偏移 offset = 0，價格容差 epsilon = 0" in touch_text
    assert "止盈 bid_high >= target" in touch_text and "ask_open / ask_low <= limit_price" in touch_text
    assert "epsilon = pip_size × 1e-6" not in touch_text

    # 取自 8nio 抽查報告第一筆 X2：同一個買高是否達標，確實取決於這個成本值。
    target, before, hit = 1.06152, 1.06148, 1.06153
    touch_threshold = target + touch["offset_price"] - touch["epsilon_price"]
    positive_threshold = target + applied["offset_price"] - applied["epsilon_price"]
    assert before < touch_threshold <= hit < positive_threshold
    assert np.nextafter(target, -np.inf) < touch_threshold


def test_zero_cost_platform_context_keeps_legacy_cost_shape():
    context = build_platform_sizing_context(
        [], [], spec={"quote_currency": "USD", "pip_size": 0.0001, "contract_size": 100_000,
                      "min_lot": 0.01, "lot_step": 0.01},
        cost=CostModel(), sizing=Sizing(), initial_balance=10_000,
        start_time="2020-01-01T00:00Z", cutoff_time="2020-01-02T00:00Z",
    )
    assert context["cost_model"] == {"mode": "data", "spread_pips": None, "slippage_pips": 0.0}
    assert "trade_through_contract" not in context


def test_trade_through_contract_documents_tolerance_for_configured_precision():
    context = build_platform_sizing_context(
        [], [], spec={"quote_currency": "USD", "pip_size": 0.0001, "contract_size": 100_000,
                      "min_lot": 0.01, "lot_step": 0.01},
        cost=CostModel(trade_through_pips=1.5), sizing=Sizing(), initial_balance=10_000,
        start_time="2020-01-01T00:00Z", cutoff_time="2020-01-02T00:00Z",
    )
    contract = context["trade_through_contract"]
    assert contract["threshold"] == \
        "upper(level) = level + offset − epsilon; lower(level) = level − offset + epsilon"
    assert "epsilon = pip_size × 1e-6" in contract["comparison_tolerance"]


def test_scalper_scale_sizing_tables_move_into_npz_and_manifest_stays_small(tmp_path):
    """剝頭皮策略逐筆資金表撐破 1 MiB：改存進 npz，manifest 只留指向；一筆都不丟。"""
    base = pd.Timestamp("2020-01-01T00:00Z")
    trades = [{"trade_id": i, "entry_time": base + pd.Timedelta(minutes=i), "exit_time": base + pd.Timedelta(minutes=i, seconds=30),
               "entry_price": 100.0, "initial_stop": 99.5, "size_factor": 1.0, "lots": 0.2, "pnl_usd": 1.0,
               "partial_exits": []} for i in range(1, 20001)]
    spec = {"quote_currency": "USD", "pip_size": 0.01, "contract_size": 1000, "min_lot": 0.1, "lot_step": 0.1, "digits": 2}
    context = build_platform_sizing_context(
        trades, trades[:5], spec=spec, cost=CostModel("data", None, 0.0), sizing=Sizing("risk", 0.1, 1.0),
        initial_balance=10_000.0, start_time=base, cutoff_time=base + pd.Timedelta(days=30))
    npz, manifest_path = write_ohlc_evidence(
        _m1(), tmp_path / "s.npz", symbol="EURUSD", tuning_start="2020-01-01T00:00Z",
        tuning_end="2020-02-01T00:00Z", warmup_start="2019-12-01T00:00Z",
        cutoff_exclusive="2020-01-01T00:30Z", timeframes=("M15",), platform_context=context)
    assert manifest_path.stat().st_size < 1024 * 1024
    pc = json.loads(manifest_path.read_text())["platform_context"]
    assert pc["trade_entries"]["rows"] == len(context["trade_entries"]) == 20000
    with np.load(npz, allow_pickle=False) as z:
        assert len(z["sizing_entries_trade_id"]) == 20000
        assert len(z["sizing_timeline_type"]) == len(context["balance_timeline"])
        assert z["sizing_entries_balance"][-1] == context["trade_entries"][-1][2]


def test_trade_entries_carry_direction_exit_reason_and_initial_row_is_explained():
    """反手規則要核下一筆方向；balance_timeline 第一行 initial 不是成交（實測 AI 腳本當成交報錯）。"""
    spec = {"quote_currency": "USD", "pip_size": 0.01, "contract_size": 1000, "min_lot": 0.1, "lot_step": 0.1, "digits": 2}
    trades = [
        {"trade_id": 1, "entry_time": "2020-01-01T00:01Z", "exit_time": "2020-01-01T00:03Z", "entry_price": 100.0,
         "initial_stop": 99.5, "pnl_usd": 5.0, "direction": "long", "exit_reason": "signal_close"},
        {"trade_id": 2, "entry_time": "2020-01-01T00:03Z", "exit_time": "2020-01-01T00:09Z", "entry_price": 100.0,
         "initial_stop": 100.5, "pnl_usd": 5.0, "direction": "short", "exit_reason": "target"},
    ]
    context = build_platform_sizing_context(
        trades, trades[:1], spec=spec, cost=CostModel(), sizing=Sizing(), initial_balance=10_000.0,
        start_time="2020-01-01T00:00Z", cutoff_time="2020-01-01T00:05Z")
    cols = context["trade_entries_columns"]
    assert cols == ["trade_id", "entry_time_ns", "balance_before_entry", "direction", "exit_reason"]
    rows = [dict(zip(cols, r)) for r in context["trade_entries"]]
    assert [r["direction"] for r in rows] == ["long", "short"]
    # 第二筆在截止後才出場：出場原因與餘額時間線同一口徑，不提前透露
    assert rows[0]["exit_reason"] == "signal_close" and rows[1]["exit_reason"] is None
    first = context["balance_timeline"][0]
    assert first[1:4] == [0, 0, "initial"]
    sem = context["balance_timeline_semantics"]
    assert set(sem) == {"initial", "partial", "final"} and "NOT a trade" in sem["initial"]
    assert "direction" in context["trade_entries_semantics"] and "legacy" in context["trade_entries_semantics"]


def test_legacy_three_column_entries_still_move_into_npz(tmp_path):
    """舊樣本的 trade_entries 只有三欄：搬進 npz 時照實際欄位，不因缺方向欄報錯。"""
    from fx.stratgen import evidence as ev
    base = pd.Timestamp("2020-01-01T00:00Z").value
    entries = [[i, base + i * 60_000_000_000, 10_000.0] for i in range(1, 12001)]
    timeline = [[base, 0, 0, "initial", 10_000.0]] + [[base + i, i, i, "final", 10_000.0] for i in range(1, 12001)]
    legacy = {"trade_entries_columns": ["trade_id", "entry_time_ns", "balance_before_entry"],
              "trade_entries": entries, "balance_timeline": timeline}
    arrays = {}
    out = ev._move_large_sizing_tables(legacy, arrays, "s.npz")
    assert out["trade_entries"]["arrays"] == ["sizing_entries_trade_id", "sizing_entries_time_ns", "sizing_entries_balance"]
    assert "sizing_entries_direction" not in arrays and len(arrays["sizing_entries_trade_id"]) == 12000
    assert "not a trade" in out["balance_timeline"]["note"]
    # 新格式：方向與出場原因也搬進去，null 存成空字串
    new = dict(legacy, trade_entries_columns=list(ev.TRADE_ENTRIES_COLUMNS),
               trade_entries=[r + (["long", None] if r[0] % 2 else ["short", "stop"]) for r in entries])
    arrays = {}
    out = ev._move_large_sizing_tables(new, arrays, "s.npz")
    assert out["trade_entries"]["arrays"][-2:] == ["sizing_entries_direction", "sizing_entries_exit_reason"]
    assert list(arrays["sizing_entries_direction"][:2]) == ["long", "short"]
    assert list(arrays["sizing_entries_exit_reason"][:2]) == ["", "stop"]
    np.savez_compressed(tmp_path / "s.npz", **arrays)
    with np.load(tmp_path / "s.npz", allow_pickle=False) as z:
        assert z["sizing_entries_direction"][1] == "short"
