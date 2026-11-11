"""時鐘閘口：未收盤不可見、等於前綴合成、副本隔離、策略不持數據。"""
import gc

import numpy as np
import pandas as pd
import pytest

from fx.backtest import run_backtest
from fx.backtest.gate import Gate, m1_as_bars
from fx.data.resample import TIMEFRAMES, resample
from fx.strategies.ma_cross import MACross

from conftest import SPEC, random_walk_m1, SYNTH_SEGMENTS

U = lambda s: pd.Timestamp(s, tz="UTC")  # noqa: E731
ALL = 10 ** 9


def gate_at(m1, now):
    g = Gate(m1)
    g._set_now(now)
    return g


def test_h4_visible_only_after_nominal_close():
    m1 = random_walk_m1(start="2024-07-08", days=4, gap_frac=0)   # 夏令時：H4 於 UTC 01/05/09/13… 開
    g = Gate(m1)
    for now, last_open in [("2024-07-10 12:30", "2024-07-10 05:00"),
                           ("2024-07-10 12:59", "2024-07-10 05:00"),
                           ("2024-07-10 13:00", "2024-07-10 09:00")]:
        g._set_now(U(now))
        b = g.bars("H4", 3)
        assert b["open_time"].iloc[-1] == U(last_open)
        assert (b["close_time"] <= U(now)).all()


def test_m1_visible_one_minute_after_open():
    m1 = random_walk_m1(start="2024-07-08", days=2, gap_frac=0)
    g = gate_at(m1, U("2024-07-08 10:00"))
    assert g.bars("M1", 1)["open_time"].iloc[0] == U("2024-07-08 09:59")
    g._set_now(U("2024-07-08 10:00:59"))
    assert g.bars("M1", 1)["open_time"].iloc[0] == U("2024-07-08 09:59")


def _now_samples(m1, k=15, seed=3):
    rng = np.random.default_rng(seed)
    nows = list(pd.to_datetime(rng.choice(m1["time"].to_numpy(), k), utc=True))
    for tf in ("M15", "H4", "D1"):                       # 緊貼收盤的時刻
        ct = resample(m1, tf)["close_time"]
        pick = ct.iloc[rng.choice(len(ct), min(5, len(ct)), replace=False)]
        nows += list(pick) + list(pick - pd.Timedelta(minutes=1))
    return nows


@pytest.mark.parametrize("tf", ["M1", *TIMEFRAMES])
def test_bars_equal_resample_of_m1_prefix(tf):
    m1 = random_walk_m1(start="2024-03-04", days=16, seed=5)     # 跨夏令時切換
    g = Gate(m1)
    for now in _now_samples(m1):
        g._set_now(now)
        got = g.bars(tf, ALL)
        prefix = m1[m1["time"] + pd.Timedelta(minutes=1) <= now]
        exp = m1_as_bars(prefix) if tf == "M1" else resample(prefix, tf)
        exp = exp[exp["close_time"] <= now].reset_index(drop=True)
        pd.testing.assert_frame_equal(got, exp, check_exact=True)


def test_last_n_bars():
    m1 = random_walk_m1(days=5)
    g = gate_at(m1, U("2024-03-06 12:00"))
    full = g.bars("M15", ALL)
    pd.testing.assert_frame_equal(g.bars("M15", 7), full.iloc[-7:].reset_index(drop=True))
    with pytest.raises(ValueError):
        g.bars("M15", 0)


def test_mutating_returned_bars_does_not_affect_gate():
    m1 = random_walk_m1(days=5)
    g = gate_at(m1, U("2024-03-06 12:00"))
    before = g.bars("H1", 20)
    b = g.bars("H1", 20)
    b["bid_close"] = 99.0
    b.iloc[0, 0] = U("2000-01-01")
    b.iloc[:5] = np.nan
    arr = g.bars("H1", 20)["bid_open"].to_numpy()
    try:
        arr[:] = 0.0
    except ValueError:                                   # 只讀視圖
        pass
    pd.testing.assert_frame_equal(g.bars("H1", 20), before)


def test_strategy_holds_no_reference_to_data():
    m1 = random_walk_m1(days=6)
    s = MACross(fast=3, slow=8)
    res = run_backtest(m1, s, symbol="X", spec=SPEC, timeframe="M15", segments=SYNTH_SEGMENTS)
    assert res.trades
    seen, todo = set(), [s]
    while todo:
        o = todo.pop()
        if id(o) in seen or isinstance(o, type) or type(o).__name__ in ("module", "function"):
            continue
        seen.add(id(o))
        assert not isinstance(o, (pd.DataFrame, pd.Series, np.ndarray, Gate)), type(o)
        todo.extend(gc.get_referents(o))
