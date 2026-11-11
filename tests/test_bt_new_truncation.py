"""新能力的截斷測試：每樣能力一個專門的測試策略，截斷點固定切在「部分平倉之後仍持倉」「掛單掛著尚未成交」。"""
import numpy as np
import pandas as pd
import pytest

from fx.backtest import CancelOrder, Close, CostModel, Modify, Open, PlaceOrder, Sizing, run_backtest
from fx.backtest.truncation import check_truncation
from fx.data.resample import resample

from conftest import SPEC, SYNTH_SEGMENTS, random_walk_m1

ONE = pd.Timedelta(minutes=1)


def _m1_dir(ctx, n=5):
    b = ctx.bars("M1", n)
    if len(b) < n:
        return None, None
    c = b["bid_close"].to_numpy()
    return (1 if c[-1] > c[0] else -1), float(c[-1])


class PartialStrat:
    """分批平倉：先平五成、再平四成，最後全平；止損不動、無止盈。"""
    def on_bar(self, ctx):
        p = ctx.position
        if p is None:
            d, last = _m1_dir(ctx)
            if d is None:
                return None
            return Open("long" if d > 0 else "short", stop=last - 0.0012 * d)
        n = len(p.partial_exits)
        if n == 0 and p.unrealized_pips > 1:
            return Close(fraction=0.5, indicators={"lots": p.lots, "initial": p.initial_lots})
        if n == 1 and p.unrealized_pips > 3:
            return Close(fraction=0.4, indicators={"lots": p.lots, "n": n})
        if p.unrealized_pips < -6 or p.unrealized_pips > 8:
            return Close(reason="走")
        return None


class ClosedListStrat:
    """看已平倉列表：上一筆虧了就反向、減半倉；快照記下看到的筆數和累計盈虧。"""
    def on_bar(self, ctx):
        if ctx.position is not None:
            return None
        d, last = _m1_dir(ctx)
        if d is None:
            return None
        ct = ctx.closed_trades
        sf = 1.0
        if ct and ct[-1].pnl_usd <= 0:
            d, sf = -d, 0.5
        snap = {"n_closed": len(ct), "sum_usd": float(sum(t.pnl_usd for t in ct)),
                "last_exit": str(ct[-1].exit_time) if ct else "", "last_reason": ct[-1].exit_reason if ct else ""}
        return Open("long" if d > 0 else "short", stop=last - 0.0008 * d, target=last + 0.0008 * d,
                    size_factor=sf, indicators=snap)


class ClearTargetStrat:
    """浮盈到 2 點就移損到保本並取消止盈；浮虧 5 點策略平倉。"""
    def on_bar(self, ctx):
        p = ctx.position
        if p is None:
            d, last = _m1_dir(ctx)
            if d is None:
                return None
            return Open("long" if d > 0 else "short", stop=last - 0.0010 * d, target=last + 0.0015 * d)
        if p.target is not None and p.unrealized_pips > 2:
            return Modify(stop=p.entry_price, clear_target=True)
        if p.unrealized_pips < -5:
            return Close()
        return None


class OrderStrat:
    """掛單：輪流掛突破單（按判定數有效）和回撤單（按時刻有效），偶爾撤單或換單。"""
    def __init__(self):
        self.k = 0

    def on_bar(self, ctx):
        self.k += 1
        p, o = ctx.position, ctx.order
        if p is not None:
            return Close() if p.unrealized_pips < -4 else None
        if o is not None:
            if o.bars_left == 1 and self.k % 3 == 0:
                return CancelOrder(reason="不等了")
            if o.bars_left is None and self.k % 5 == 0:
                b = ctx.bars("M1", 8)
                hi = float(b["ask_high"].max())
                return PlaceOrder("stop", "long", hi + 0.0001, hi - 0.0010, expire_bars=2)
            return None
        b = ctx.bars("M1", 8)
        if len(b) < 8:
            return None
        hi, lo = float(b["ask_high"].max()), float(b["bid_low"].min())
        if self.k % 2 == 0:
            d = 1 if self.k % 4 == 0 else -1
            px = hi + 0.0002 if d > 0 else lo - 0.0002
            return PlaceOrder("stop", "long" if d > 0 else "short", px, px - 0.0010 * d,
                              target=px + 0.0012 * d, expire_bars=3, indicators={"hi": hi, "lo": lo})
        return PlaceOrder("limit", "long", lo - 0.0001, lo - 0.0011, target=hi,
                          expire_at=ctx.now + pd.Timedelta(minutes=40), size_factor=0.5)


def _cuts(full, m1, tf, seed=3, k=6):
    rng = np.random.default_rng(seed)
    cuts = list(pd.to_datetime(rng.choice(m1["time"].to_numpy()[300:], k, replace=False), utc=True))
    ct = resample(m1, tf)["close_time"]
    cuts += list(ct.iloc[rng.choice(np.arange(20, len(ct)), 3, replace=False)])
    part, work = [], []
    for t in full.trades:
        for x in t.get("partial_exits") or ():
            if x["time"] + ONE <= t["exit_time"]:
                part.append(x["time"] + ONE)                 # 部分平倉成交那根收盤後、仍持倉
    for o in full.orders:
        if o["end_time"] > o["placed_time"] + ONE:
            work.append(o["placed_time"] + ONE)              # 掛單生效那根收盤後、仍未成交
    return cuts + part[:6] + work[:6], part, work


CASES = [
    ("partial", PartialStrat, "M15", {"sizing": Sizing("fixed", lots=0.37), "cost": CostModel(slippage_pips=0.2)}),
    ("closed", ClosedListStrat, "M15", {"sizing": Sizing("risk", risk_pct=1)}),
    ("clear_target", ClearTargetStrat, "M5", {}),
    ("order", OrderStrat, "M15", {"cost": CostModel(slippage_pips=0.3), "sizing": Sizing("risk", risk_pct=2)}),
]


@pytest.mark.parametrize("name,cls,tf,kw", CASES, ids=[c[0] for c in CASES])
def test_new_capability_truncation(name, cls, tf, kw):
    m1 = random_walk_m1(days=6, seed=21)
    common = dict(symbol="X", spec=SPEC, timeframe=tf, segments=SYNTH_SEGMENTS, **kw)
    full = run_backtest(m1, cls(), **common)
    assert len(full.trades) > 10
    cuts, part, work = _cuts(full, m1, tf)
    rep = check_truncation(cls, m1, cuts, **common)
    assert any(r["open"] for r in rep.values())
    if name == "partial":
        assert part and sum(r["partial"] for r in rep.values()) >= 3
        assert any(len(t.get("partial_exits") or ()) == 2 for t in full.trades)
    if name == "closed":
        assert full.trades[-1]["indicators"]["n_closed"] == len(full.trades) - 1
        assert any(t["size_factor"] == 0.5 for t in full.trades)
    if name == "clear_target":
        assert any(m["field"] == "target" and m["new"] is None for t in full.trades for m in t["modifications"])
    if name == "order":
        assert work and sum(r["order"] for r in rep.values()) >= 3
        st = {o["status"] for o in full.orders}
        assert {"filled", "expired", "cancelled"} <= st, st
        assert any(t.get("entry_order", {}).get("kind") == "limit" for t in full.trades)
        assert any(t.get("entry_order", {}).get("kind") == "stop" for t in full.trades)


def test_partial_state_lookahead_would_be_caught():
    """反例：部分平倉比例取決於判定時刻之後的 M1（繞過閘口偷看）⟹ 截斷測試必須判失敗。"""
    m1 = random_walk_m1(days=4, seed=5)

    class Peek(PartialStrat):
        def on_bar(self, ctx):
            ins = super().on_bar(ctx)
            if isinstance(ins, Close) and ins.fraction != 1.0:
                raw = ctx._gate._m1                          # 偷看：運行數據裡判定時刻之後的 M1
                later = raw[raw["time"] >= ctx.now + pd.Timedelta(minutes=30)]
                return Close(fraction=0.3 if len(later) else 0.6)
            return ins

    common = dict(symbol="X", spec=SPEC, timeframe="M15", segments=SYNTH_SEGMENTS, sizing=Sizing("fixed", lots=0.37))
    full = run_backtest(m1, Peek(), **common)
    cuts, part, _ = _cuts(full, m1, "M15")
    with pytest.raises(AssertionError, match="不一致"):
        check_truncation(Peek, m1, cuts, **common)
