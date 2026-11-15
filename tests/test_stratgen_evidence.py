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
    data = {"time": times, "volume": np.ones(rows)}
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
        assert not any("pnl" in key or "trade" in key or "indicator" in key for key in z.files)
    assert manifest["rows_by_timeframe"] == {"M1": len(frame), "M15": len(expected)}
    assert "partial edge bars are preserved" in manifest["higher_timeframe_gap_policy"]
    assert manifest["sha256"] == hashlib.sha256(npz.read_bytes()).hexdigest()
    assert manifest["size_bytes"] == npz.stat().st_size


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
         "pnl_usd": -10.0},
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
    assert context["trade_entries"][1] == [2, pd.Timestamp("2020-01-01T00:04Z").value, 10_050.0]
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
