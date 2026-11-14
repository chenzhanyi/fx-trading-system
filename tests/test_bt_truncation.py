"""通用截斷測試：示例策略在多個 T 上通過；偷看的策略必須被判失敗；重跑完全相同。"""
import json

import numpy as np
import pandas as pd
import pytest

from fx.backtest import CostModel, Modify, Open, Sizing, run_backtest
from fx.backtest.ledger import _jsonable, write_run
from fx.backtest.truncation import check_truncation
from fx.data.resample import resample
from fx.strategies.ma_cross import MACross

from conftest import SPEC, random_walk_m1, SYNTH_SEGMENTS


def cut_times(m1, tf, k=12, seed=7):
    """隨機時刻 + 判定 K 線收盤當刻及其前後一分鐘。"""
    rng = np.random.default_rng(seed)
    cuts = list(pd.to_datetime(rng.choice(m1["time"].to_numpy()[200:], k, replace=False), utc=True))
    ct = resample(m1, tf)["close_time"]
    pick = ct.iloc[rng.choice(np.arange(20, len(ct)), 4, replace=False)]
    one = pd.Timedelta(minutes=1)
    return cuts + list(pick) + list(pick - one) + list(pick + one)


class TrailMA(MACross):
    """示例策略加保本移損，用來覆蓋「改單」路徑。"""
    def on_bar(self, ctx):
        ins = super().on_bar(ctx)
        p = ctx.position
        if ins is None and p is not None and p.unrealized_pips > 3 and p.stop != p.entry_price:
            return Modify(stop=p.entry_price)
        return ins


class M1Momentum:
    """用判定時刻前最後幾根 M1 決策，讓「多看一根 M1」也會改變決策。"""
    def on_bar(self, ctx):
        if ctx.position is not None:
            return None
        b = ctx.bars("M1", 6)
        if len(b) < 6:
            return None
        c = b["bid_close"].to_numpy()
        up = c[-1] > c[0]
        return Open("long" if up else "short", stop=c[-1] - 0.001 if up else c[-1] + 0.001,
                    target=c[-1] + 0.001 if up else c[-1] - 0.001)


CASES = [
    ("M15", M1Momentum, {}),
    ("M15", lambda: MACross(fast=3, slow=8), {}),
    ("M5", lambda: MACross(fast=5, slow=20, atr_mult=1.0, rr=1.5),
     {"cost": CostModel("fixed", spread_pips=1.0, slippage_pips=0.3), "sizing": Sizing("risk", risk_pct=2)}),
    ("H1", lambda: MACross(fast=2, slow=5), {"sizing": Sizing("fixed", lots=1.0)}),
    ("M15", lambda: TrailMA(fast=3, slow=8, rr=4.0), {"cost": CostModel(slippage_pips=0.2)}),
]


@pytest.mark.parametrize("tf,factory,kw", CASES)
def test_example_strategy_passes_truncation(tf, factory, kw):
    m1 = random_walk_m1(days=21, seed=11)
    start = m1["time"].iloc[0] + pd.Timedelta(days=1)
    rep = check_truncation(factory, m1, cut_times(m1, tf), symbol="X", spec=SPEC, timeframe=tf,
                           start=start, segments=SYNTH_SEGMENTS, **kw)
    # 測試不能是空轉：要有已平倉交易、也要有切在持倉中的 T
    assert max(r["closed"] for r in rep.values()) >= 5
    assert any(r["open"] for r in rep.values())


def test_trailing_case_actually_modifies():
    m1 = random_walk_m1(days=21, seed=11)
    res = run_backtest(m1, TrailMA(fast=3, slow=8, rr=4.0), symbol="X", spec=SPEC, timeframe="M15",
                       segments=SYNTH_SEGMENTS)
    assert sum(len(t["modifications"]) for t in res.trades) >= 3


def test_truncation_can_reuse_full_rerun_with_snapshots(monkeypatch):
    """重用完整重跑的快照，不另跑第三次完整區間。"""
    import fx.backtest.truncation as truncation

    m1 = random_walk_m1(days=10, seed=17)
    start = m1["time"].iloc[0] + pd.Timedelta(days=1)
    cuts = cut_times(m1, "M15", k=3)
    kw = dict(symbol="X", spec=SPEC, timeframe="M15", start=start, segments=SYNTH_SEGMENTS)
    full = run_backtest(m1, MACross(fast=3, slow=8), snapshots=cuts, **kw)
    calls = []
    real_run = truncation.run_backtest

    def counted_run(*args, **kwargs):
        calls.append(kwargs.get("end"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(truncation, "run_backtest", counted_run)
    events, timings = [], {}
    reused = truncation.check_truncation(lambda: MACross(fast=3, slow=8), m1, cuts,
                                         full_result=full, progress=events.append, timings=timings, **kw)
    standalone = truncation.check_truncation(lambda: MACross(fast=3, slow=8), m1, cuts, **kw)
    assert reused == standalone
    assert len(calls) == 2 * len(cuts) + 1  # 僅 standalone 呼叫多跑一次完整基線
    assert len(events) == 2 * len(cuts) and all("PROGRESS phase=truncation" in event for event in events)
    assert len(timings["cuts"]) == len(cuts) and all(item["passed"] for item in timings["cuts"])
    with pytest.raises(ValueError, match="快照"):
        truncation.check_truncation(lambda: MACross(fast=3, slow=8), m1, cuts,
                                    full_result=run_backtest(m1, MACross(fast=3, slow=8), **kw), **kw)


# ---------- 截斷測試要有牙齒 ----------

class PeekFuture:
    """繞過閘口，直接翻閘口內部的完整 M1，看 30 分鐘後的價格。"""
    def on_bar(self, ctx):
        m1 = ctx._gate._m1
        fut = m1[m1["time"] >= ctx.now + pd.Timedelta(minutes=30)]
        if ctx.position is not None or fut.empty:
            return None if ctx.position is None else _close_if_old(ctx)
        last = ctx.bars("M1", 1)["bid_close"].iloc[-1]
        up = fut["bid_close"].iloc[0] > last
        return Open("long" if up else "short", stop=last - 0.005 if up else last + 0.005)


def _close_if_old(ctx):
    from fx.backtest import Close
    return Close() if ctx.now - ctx.position.entry_time >= pd.Timedelta(minutes=30) else None


class PeekUnfinishedBar:
    """自己用完整數據合成 H1，偷看「當前未收盤那根」的走向（舊式預算再截斷的典型漏洞）。"""
    def __init__(self):
        self.h1 = None

    def on_bar(self, ctx):
        if self.h1 is None:
            self.h1 = resample(ctx._gate._m1, "H1")
        if ctx.position is not None:
            return _close_if_old(ctx)
        cur = self.h1[(self.h1["open_time"] <= ctx.now) & (self.h1["close_time"] > ctx.now)]
        if cur.empty:
            return None
        up = cur["bid_close"].iloc[0] > cur["bid_open"].iloc[0]
        last = ctx.bars("M1", 1)["bid_close"].iloc[-1]
        return Open("long" if up else "short", stop=last - 0.005 if up else last + 0.005)


@pytest.mark.parametrize("cheat", [PeekFuture, PeekUnfinishedBar])
def test_truncation_catches_peeking_strategy(cheat):
    m1 = random_walk_m1(days=10, seed=2)
    with pytest.raises(AssertionError, match="截斷於"):
        check_truncation(cheat, m1, cut_times(m1, "M15"), symbol="X", spec=SPEC, timeframe="M15",
                         segments=SYNTH_SEGMENTS)


# ---------- 重跑相同 ----------

def test_rerun_identical(tmp_path):
    m1 = random_walk_m1(days=14, seed=4)
    kw = dict(symbol="X", spec=SPEC, timeframe="M15", sizing=Sizing("risk", risk_pct=1),
              segments=SYNTH_SEGMENTS)
    a = run_backtest(m1, MACross(fast=3, slow=8), **kw)
    b = run_backtest(m1, MACross(fast=3, slow=8), **kw)
    assert len(a.trades) > 10
    assert json.dumps(_jsonable(a.trades)) == json.dumps(_jsonable(b.trades))
    assert a.rejects == b.rejects and a.final_state == b.final_state
    write_run(tmp_path / "a", a)
    write_run(tmp_path / "b", b)
    for f in ("trades.json", "rejects.json", "params.json", "summary.json"):
        assert (tmp_path / "a" / f).read_bytes() == (tmp_path / "b" / f).read_bytes()


# ---------- 真實數據（slow） ----------

@pytest.mark.slow
def test_real_eurusd_2019_truncation():
    from fx.data import config, store
    if not (store.m1_dir(config.data_dir(), "EURUSD") / "2019.parquet").exists():
        pytest.skip("沒有 EURUSD 2019 真實數據")
    m1 = store.read_m1(config.data_dir(), "EURUSD", years=[2019])
    spec = config.symbol("EURUSD")
    cuts = [pd.Timestamp(s, tz="UTC") for s in
            ("2019-02-13 14:37", "2019-03-29 20:00", "2019-05-06 08:15", "2019-06-21 15:44",
                      "2019-09-02 00:00", "2019-12-31 21:30")]
    rep = check_truncation(MACross, m1, cuts, symbol="EURUSD", spec=spec, timeframe="M15",
                           start=pd.Timestamp("2019-01-07", tz="UTC"),
                           sizing=Sizing("risk", risk_pct=1.0))
    assert max(r["closed"] for r in rep.values()) > 20
