"""開倉指令的倉位比例 size_factor。"""
import hashlib
import json

import pandas as pd
import pytest

from fx.backtest import CostModel, Open, Sizing, run_backtest
from fx.backtest.ledger import _jsonable
from fx.strategies.ma_cross import MACross

from conftest import SPEC, SYNTH_SEGMENTS, make_m1, random_walk_m1

# 加 size_factor 之前（commit bbc0aec 的引擎）跑出的成交與被拒指令的 sha256。
# 默認 1.0、不帶平倉快照時，除新增的 size_factor、exit_indicators 欄位外，結果必須逐筆不變。
GOLDEN = {
    (4, "risk1"): (65, "ab540ca694b57b2e8b58dafbf3734ceee271fa357bf26cf1dbf4bdb64d50ce80"),
    (11, "fixed037"): (64, "999ef016b19329f334240acfb43bf4c2864a921a3bde453ea120b35c4360b25b"),
    (5, "risk25"): (76, "c772f3a59267aabb17d652114107e02d6e11cde3f6cc9da0ce3e493be067d9bf"),
}
SIZINGS = {"risk1": Sizing("risk", risk_pct=1), "fixed037": Sizing("fixed", lots=0.37),
           "risk25": Sizing("risk", risk_pct=2.5)}


@pytest.mark.parametrize("seed,sz", list(GOLDEN))
def test_default_factor_leaves_results_unchanged(seed, sz):
    m1 = random_walk_m1(days=14, seed=seed)
    r = run_backtest(m1, MACross(fast=3, slow=8), symbol="X", spec=SPEC, timeframe="M15", sizing=SIZINGS[sz],
                     cost=CostModel(slippage_pips=0.2), segments=SYNTH_SEGMENTS)
    assert all(t["size_factor"] == 1.0 for t in r.trades)
    assert all(t["exit_indicators"] == {} for t in r.trades)      # ma_cross 不帶平倉快照
    tr = [{k: v for k, v in t.items() if k not in ("size_factor", "exit_indicators")} for t in r.trades]
    h = hashlib.sha256(json.dumps(_jsonable({"t": tr, "r": r.rejects}), sort_keys=True).encode()).hexdigest()
    assert (len(tr), h) == GOLDEN[(seed, sz)]


@pytest.mark.parametrize("bad", [0, 0.0, -0.5, 1.01, 2, float("nan"), float("inf"), True, "0.5"])
def test_factor_out_of_range_rejected_at_construction(bad):
    with pytest.raises(ValueError, match="倉位比例"):
        Open("long", stop=1.0, size_factor=bad)


@pytest.mark.parametrize("good", [1, 1.0, 0.5, 1e-6])
def test_factor_in_range_ok(good):
    assert Open("long", stop=1.0, size_factor=good).size_factor == good


U = lambda s: pd.Timestamp(f"2024-07-10 {s}", tz="UTC")  # noqa: E731


class OneShot:
    def __init__(self, factor, stop=1.0950):
        self.factor, self.stop, self.done = factor, stop, False

    def on_bar(self, ctx):
        if self.done:
            return None
        self.done = True
        return Open("long", stop=self.stop, target=1.2, size_factor=self.factor)


def _m1(n=30):
    return make_m1(pd.date_range("2024-07-10 10:00", periods=n, freq="1min", tz="UTC"))


def _run(factor, sizing, stop=1.0950):
    return run_backtest(_m1(), OneShot(factor, stop), symbol="EURUSD", spec=SPEC, timeframe="M5",
                        sizing=sizing, segments=SYNTH_SEGMENTS)


def test_factor_scales_and_floors_to_step():
    r = _run(0.5, Sizing("fixed", lots=0.15))
    assert r.trades[0]["lots"] == pytest.approx(0.07) and r.trades[0]["size_factor"] == 0.5   # 0.075 → 0.07
    r = _run(0.3, Sizing("risk", risk_pct=1.0))          # 基礎 10000×1%÷(0.0051×100000)=0.19 → ×0.3=0.057 → 0.05
    assert r.trades[0]["lots"] == pytest.approx(0.05)


def test_factor_below_min_lot_is_rejected_not_bumped():
    r = _run(0.5, Sizing("fixed", lots=0.01))
    assert r.trades == [] and len(r.rejects) == 1
    why = r.rejects[0]["reason"]
    assert "倉位比例 0.5" in why and "低於最小手" in why and r.rejects[0]["bar_time"] is not None


def test_close_indicators_recorded():
    from fx.backtest import Close

    class S:
        def __init__(self):
            self.n = 0

        def on_bar(self, ctx):
            self.n += 1
            if self.n == 1:
                return Open("long", stop=1.05, target=1.2)
            if self.n == 2:
                return Close("試平", indicators={"fast": 1.1, "fast_r": 1.1})
            return None
    r = run_backtest(_m1(), S(), symbol="EURUSD", spec=SPEC, timeframe="M5", sizing=Sizing("fixed", lots=0.1),
                     segments=SYNTH_SEGMENTS)
    t = r.trades[0]
    assert t["exit_reason"] == "signal_close" and t["exit_indicators"] == {"fast": 1.1, "fast_r": 1.1}
    assert Close().indicators == {} and Close("x").reason == "x"
