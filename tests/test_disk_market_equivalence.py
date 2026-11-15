"""DiskMarket（遠端回測的磁碟行情）與內存閘口逐欄相同。

M1 走預建窗口的快路徑；這裡對各週期、各 n、各種邊界時刻斷言：
磁碟閘口交出的表 == 內存閘口交出的表 == 改動前的逐次拼裝（_m1_frame），
值、dtype、欄序、索引、時區全部相同。另有端到端：磁碟回測與內存回測結果相同。
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from conftest import random_walk_m1
from fx.backtest import CostModel, Sizing, run_backtest
from fx.backtest import disk_market
from fx.backtest.disk_market import DiskMarket, run_disk_backtest
from fx.backtest.gate import Gate, M1_STEP
from fx.backtest.strategy import Open
from fx.data import config, store
from fx.data.resample import TIMEFRAMES
from fx.strategies.ma_cross import MACross

SYMBOL = "EURUSD"
PIP = 0.0001
UTC = "UTC"


def _market(segments, seed=0):
    parts = []
    for i, (start, days) in enumerate(segments):
        df = random_walk_m1(start=start, days=days, seed=seed + i)
        # 多個來源，驗證來源字串映射
        rng = np.random.default_rng(seed + 100 + i)
        df["source"] = np.where(rng.random(len(df)) < 0.3, "oanda", "archive")
        parts.append(df)
    return pd.concat(parts, ignore_index=True)


# 跨年、月界（含紐約 17:00 分區邊界）、美國夏令時開始與結束、週末休市。
SEGMENTS = [("2019-12-23", 14), ("2020-02-24", 18), ("2020-10-26", 9)]


def assert_same(left, right):
    assert_frame_equal(left, right, check_dtype=True, check_exact=True,
                       check_index_type=True, check_column_type=True, check_freq=True)
    assert isinstance(left.index, pd.RangeIndex) and isinstance(right.index, pd.RangeIndex)
    for col in ("open_time", "close_time"):
        assert str(left[col].dt.tz) == UTC and str(right[col].dt.tz) == UTC


@pytest.fixture(scope="module")
def markets(tmp_path_factory):
    root = tmp_path_factory.mktemp("disk_eq")
    data = root / "data"
    store.merge_write(data, SYMBOL, _market(SEGMENTS))
    full = store.read_m1(data, SYMBOL)
    warm = full["time"].iloc[0] - pd.Timedelta(hours=5)          # 從數據集第一根開始
    end = pd.Timestamp("2020-11-03 13:37", tz=UTC)
    out = {}
    for mode in ("fixed", "data"):
        cost = CostModel(mode, 1.3 if mode == "fixed" else None, 0.0)
        work = root / f"work_{mode}"
        work.mkdir()
        disk = DiskMarket(work, data, SYMBOL, warm, end, cost, PIP)
        m1 = full[(full["time"] >= warm) & (full["time"] + M1_STEP <= end)].reset_index(drop=True)
        out[mode] = (disk, Gate(cost.apply(m1, PIP)), m1)
    return out


def _nows(m1):
    t = m1["time"]
    fixed = [
        t.iloc[0], t.iloc[0] + M1_STEP, t.iloc[1] + M1_STEP, t.iloc[5] + M1_STEP,   # 第一批 K 線
        t.iloc[0] - pd.Timedelta(days=1),                                          # 數據之前
        "2019-12-31 22:00", "2020-01-01 00:00", "2020-01-01 00:01", "2020-01-02 22:00",  # 跨年
        "2020-01-31 22:00", "2020-02-29 22:00", "2020-03-01 00:00",               # 月界（紐約17:00）
        "2020-02-28 21:59", "2020-02-28 22:00", "2020-02-28 22:01",               # 週五收盤
        "2020-02-29 12:00", "2020-03-01 21:00", "2020-03-01 22:05",               # 週末休市 / 開盤
        "2020-03-08 06:59", "2020-03-08 07:00", "2020-03-08 21:00", "2020-03-09 21:00",  # 夏令時開始
        "2020-10-31 23:00", "2020-11-01 06:00", "2020-11-01 22:00", "2020-11-02 22:00",  # 夏令時結束
        t.iloc[-1] + M1_STEP, t.iloc[-1] + pd.Timedelta(days=3),                   # 末根與其後
    ]
    nows = [pd.Timestamp(x, tz=UTC) if isinstance(x, str) else pd.Timestamp(x) for x in fixed]
    rng = np.random.default_rng(7)
    picks = t.iloc[rng.integers(0, len(t), 30)] + pd.to_timedelta(rng.integers(0, 3, 30), unit="min")
    return nows + [pd.Timestamp(x) for x in picks]


def _ns(m1):
    rows = len(m1)
    return [1, 2, 37, 400, 45_000, rows + 1_000]   # 45_000 > 一個月的 M1；最後一個 > 全部歷史


@pytest.mark.parametrize("mode", ["fixed", "data"])
@pytest.mark.parametrize("order", ["forward", "shuffled"])
@pytest.mark.parametrize("window", ["default", "tiny"])
def test_m1_bars_identical_to_memory_gate_and_reference_assembly(markets, monkeypatch, mode, order, window):
    if window == "tiny":   # 逼出頻繁重建窗口、以及長回看繞過窗口的路徑
        monkeypatch.setattr(disk_market, "M1_WINDOW_AHEAD", 97)
        monkeypatch.setattr(disk_market, "M1_WINDOW_LOOKBACK", 500)
    disk, mem, m1 = markets[mode]
    disk._m1_window, disk._m1_span, disk._m1_lookback = None, (0, 0), 0
    nows = sorted(_nows(m1))
    if order == "shuffled":
        nows = [nows[i] for i in np.random.default_rng(11).permutation(len(nows))]
    for now in nows:
        disk._set_now(now)
        mem._set_now(now)
        for n in _ns(m1):
            got = disk.bars("M1", n)
            end = int(disk.columns["time"].searchsorted(now.value - M1_STEP.value, side="right"))
            assert_same(got, disk._m1_frame(slice(max(0, end - n), end)))   # 改動前的拼裝
            if end == 0:
                # 既有差異（改動前就如此，保持原樣）：now 早於第一根 M1 時磁碟閘口交出空表，
                # 時間欄是 datetime64[s] 而非 [ns]。引擎只在有 K 線收盤的時刻判定，碰不到。
                assert got.empty and mem.bars("M1", n).empty
                continue
            assert_same(got, mem.bars("M1", n))
            got.iloc[:, 2] = -1.0                                            # 交出的是副本
            assert_same(disk.bars("M1", n), mem.bars("M1", n))


@pytest.mark.parametrize("mode", ["fixed", "data"])
@pytest.mark.parametrize("tf", TIMEFRAMES)
def test_higher_timeframe_bars_identical_to_memory_gate(markets, mode, tf):
    disk, mem, m1 = markets[mode]
    for now in sorted(_nows(m1)):
        disk._set_now(now)
        mem._set_now(now)
        for n in (1, 2, 37, 400, 45_000):
            assert_same(disk.bars(tf, n), mem.bars(tf, n))


@pytest.mark.parametrize("mode", ["fixed", "data"])
def test_disk_columns_hold_every_m1_row(markets, mode):
    """逐年只解碼一次後，落盤的每一行仍與內存 M1（同樣加成本）相同。"""
    disk, mem, m1 = markets[mode]
    ref = CostModel(mode, 1.3 if mode == "fixed" else None, 0.0).apply(m1, PIP)
    assert disk.rows == len(ref)
    assert np.array_equal(disk.columns["time"], ref["time"].to_numpy("datetime64[ns]").view("int64"))
    for col in ("bid_open", "bid_high", "bid_low", "bid_close",
                "ask_open", "ask_high", "ask_low", "ask_close", "volume"):
        assert np.array_equal(disk.columns[col], ref[col].to_numpy("float64"))
    assert [disk.sources[i] for i in disk.columns["source"]] == ref["source"].tolist()


def test_window_memory_is_bounded(markets, monkeypatch):
    disk, _, m1 = markets["data"]
    disk._m1_window, disk._m1_span, disk._m1_lookback = None, (0, 0), 0
    biggest = 0
    for now in sorted(_nows(m1)):
        disk._set_now(now)
        for n in _ns(m1):
            disk.bars("M1", n)
            if disk._m1_window is not None:
                biggest = max(biggest, len(disk._m1_window))
    assert 0 < biggest <= disk_market.M1_WINDOW_AHEAD + disk_market.M1_WINDOW_LOOKBACK


# ── 端到端 ──────────────────────────────────────────────
class MixedM1:
    """判定週期任意；每次取長度輪換的 M1 回看，最後一根中間價高於均值就做多。"""
    LOOKBACKS = (3, 250, 61, 1_800, 9)

    def __init__(self):
        self.i = 0

    def on_bar(self, ctx):
        n = self.LOOKBACKS[self.i % len(self.LOOKBACKS)]
        self.i += 1
        b = ctx.bars("M1", n)
        if len(b) < 3 or ctx.position is not None:
            return None
        mid = ((b["bid_close"] + b["ask_close"]) / 2).to_numpy()
        if mid[-1] <= mid.mean():
            return None
        return Open("long", stop=mid[-1] - 0.0015, target=mid[-1] + 0.0010)


@pytest.mark.parametrize("window", ["default", "tiny"])
@pytest.mark.parametrize("timeframe,make", [
    ("M1", lambda: MACross(fast=20, slow=150)),
    ("M1", MixedM1),
    ("M15", MixedM1),
    ("H1", lambda: MACross(fast=3, slow=8)),
    ("D1", lambda: MACross(fast=2, slow=3)),
])
def test_disk_backtest_identical_to_memory_backtest(tmp_path, monkeypatch, window, timeframe, make):
    if window == "tiny":
        monkeypatch.setattr(disk_market, "M1_WINDOW_AHEAD", 113)
        monkeypatch.setattr(disk_market, "M1_WINDOW_LOOKBACK", 200)
    data, work = tmp_path / "data", tmp_path / "work"
    work.mkdir()
    store.merge_write(data, SYMBOL, _market([("2019-12-26", 10), ("2020-02-27", 12)], seed=5))
    start = pd.Timestamp("2019-12-30", tz=UTC)
    end = pd.Timestamp("2020-03-10 05:43", tz=UTC)
    warm = start - pd.Timedelta(days=3)
    market = store.read_m1(data, SYMBOL)
    market = market.loc[(market.time >= warm) & (market.time + M1_STEP <= end)]
    options = dict(symbol=SYMBOL, spec=config.symbol(SYMBOL), timeframe=timeframe, start=start, end=end,
                   cost=CostModel("fixed", 1.1, 0.2), sizing=Sizing("fixed", lots=0.1),
                   initial_balance=10000, segments=config.settings()["segments"])
    expected = run_backtest(market, make(), **options)
    actual, rows = run_disk_backtest(work, data, make(), warm=warm, **options)
    assert rows == len(market)
    assert actual.n_decisions == expected.n_decisions
    assert actual.trades == expected.trades and actual.rejects == expected.rejects
    assert actual == expected
    if timeframe == "M1":
        assert expected.trades, "端到端用例必須真的有成交"
