"""新能力的成交規則：分批平倉、已平倉列表、取消止盈、掛單。手算可驗的小例子。

基準 bid=1.1000、ask=1.1002（點差 2 點，半點差 1 點），判定週期 M5，0.1 手每點 1 美元。
"""
import math

import pandas as pd
import pytest

from fx.backtest import CancelOrder, Close, CostModel, Modify, Open, PlaceOrder, Sizing, run_backtest
from fx.backtest.ledger import summarize

from conftest import SPEC, SYNTH_SEGMENTS

U = lambda s: pd.Timestamp(f"2024-07-10 {s}", tz="UTC")  # noqa: E731


def m1(over=None, n=20, base=1.1000, spread=0.0002, start="2024-07-10 10:00"):
    """over：{第幾分鐘: (bid o, h, l, c)}；其餘各分鐘四價皆為 base。"""
    over = over or {}
    rows = []
    for k, t in enumerate(pd.date_range(start, periods=n, freq="1min", tz="UTC")):
        o, h, lo, c = over.get(k, (base,) * 4)
        rows.append({"time": t, "bid_open": o, "bid_high": h, "bid_low": lo, "bid_close": c,
                     "ask_open": o + spread, "ask_high": h + spread, "ask_low": lo + spread,
                     "ask_close": c + spread, "volume": 1.0, "source": "archive"})
    return pd.DataFrame(rows)


class Script:
    """按預定時刻返回指令；記下每次判定看到的 ctx。"""
    def __init__(self, plan):
        self.plan = {pd.Timestamp(k): v for k, v in plan.items()}
        self.seen = {}

    def on_bar(self, ctx):
        self.seen[ctx.now] = {"position": ctx.position, "equity": ctx.equity, "closed": ctx.closed_trades,
                              "order": ctx.order}
        v = self.plan.get(ctx.now)
        return v(ctx) if callable(v) else v


def run(data, plan, spec=SPEC, **kw):
    kw.setdefault("sizing", Sizing("fixed", lots=0.1))
    s = Script(plan)
    r = run_backtest(data, s, symbol="EURUSD", spec=spec, timeframe="M5", segments=SYNTH_SEGMENTS, **kw)
    r.script = s
    return r


def one(res):
    assert len(res.trades) == 1, res.rejects
    return res.trades[0]


A = pytest.approx


# ══════════ 1. 分批平倉 ══════════

def test_partial_close_basic_prices_lots_pnl_costs():
    d = m1({10: (1.1020,) * 4})
    r = run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close(reason="半倉", fraction=0.5)})
    t = one(r)
    assert t["lots"] == 0.1 and t["exit_lots"] == 0.05
    (px,) = t["partial_exits"]
    assert px["time"] == U("10:10") and px["signal_time"] == U("10:10")
    assert px["price"] == A(1.1020) and px["lots"] == 0.05 and px["lots_after"] == 0.05
    assert px["pnl_pips"] == A(18) and px["pnl_usd"] == A(9.0) and px["note"] == "半倉"
    assert px["cost_usd"] == A((1 + 1) * 0.5)               # 分攤的入場半點差 + 這次出場半點差，0.05 手每點 0.5 美元
    assert px["balance_after"] == A(10009.0)
    # 剩下 0.05 手數據結束時按 bid_close 1.1000 強平：-2 點 × 0.5 = -1
    assert t["exit_reason"] == "end_of_data" and t["exit_price"] == A(1.1000)
    assert t["pnl_usd"] == A(8.0) and t["balance_after"] == A(10008.0) and r.balance == A(10008.0)
    assert t["pnl_pips"] == A(8.0)                           # 按開倉手數加權
    assert t["avg_exit_price"] == A(1.1010)
    assert t["pnl_pips"] == A((t["avg_exit_price"] - t["entry_price"]) / 0.0001)
    assert t["cost_pips"] == A(2.0) and t["cost_usd"] == A(2.0)
    assert t["cost_pips"] == A(t["entry_spread_pips"] + t["exit_spread_pips"] + t["slippage_pips"])
    # 判定時看到的持倉
    seen = r.script.seen[U("10:15")]
    p = seen["position"]
    assert p.lots == 0.05 and p.initial_lots == 0.1 and len(p.partial_exits) == 1
    assert p.partial_exits[0].pnl_usd == A(9.0)
    assert seen["equity"] == A(10009.0 - 1.0)                 # 已落袋 + 剩下 0.05 手的浮虧


def test_partial_close_slippage_and_short():
    d = m1({10: (1.0980,) * 4})
    r = run(d, {U("10:05"): Open("short", stop=1.1050), U("10:10"): Close(fraction=0.5)},
            cost=CostModel(slippage_pips=0.5))
    t = one(r)
    px = t["partial_exits"][0]
    assert t["entry_price"] == A(1.1000 - 0.00005)
    assert px["price"] == A(1.0982 + 0.00005)                 # 空單平倉按賣價開盤 + 滑點
    assert px["pnl_pips"] == A((1.09995 - 1.09825) / 0.0001)
    # 滑點：入場 0.5 + 出場按手數加權（部分平倉 0.5 × 一半；數據結束強平不計滑點）= 0.75
    assert t["slippage_pips"] == A(0.75)
    assert t["slippage_usd"] == A(0.75 * 1.0)
    legs = px["pnl_usd"] + (t["pnl_usd"] - px["pnl_usd"])
    assert legs == A(t["pnl_usd"])


def test_partial_then_stop_out_and_summary_equity_steps():
    d = m1({12: (1.1000, 1.1000, 1.0985, 1.0990)})
    r = run(d, {U("10:05"): Open("long", stop=1.0990), U("10:10"): Close(fraction=0.5)})
    t = one(r)
    assert t["partial_exits"][0]["pnl_usd"] == A(-1.0)        # 1.1000 - 1.1002 = -2 點 × 0.5
    assert t["exit_reason"] == "stop" and t["exit_time"] == U("10:12") and t["exit_price"] == A(1.0990)
    assert t["exit_lots"] == 0.05 and t["pnl_usd"] == A(-1.0 - 6.0)
    s = summarize(r.trades, 10000.0)
    assert s["n_trades"] == 1 and s["n_partial_exits"] == 1 and s["net_pnl_usd"] == A(-7.0)
    assert s["final_balance"] == A(9993.0) and s["max_drawdown_usd"] == A(7.0)


def test_partial_drawdown_counts_intermediate_steps():
    """先落袋盈利、再虧回：逐筆合計看不到的高點，逐次落袋的資金曲線看得到。"""
    d = m1({10: (1.1022,) * 4, 12: (1.1000, 1.1000, 1.0985, 1.0990)})
    r = run(d, {U("10:05"): Open("long", stop=1.0990), U("10:10"): Close(fraction=0.5)})
    t = one(r)
    assert t["partial_exits"][0]["pnl_usd"] == A(10.0) and t["pnl_usd"] == A(10.0 - 6.0)
    s = summarize(r.trades, 10000.0)
    assert s["max_drawdown_usd"] == A(6.0)                   # 10010 → 10004


def test_partial_multiple_times_rounding():
    d = m1()
    r = run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close(fraction=0.5),
                U("10:15"): Close(fraction=0.5)})
    t = one(r)
    assert [x["lots"] for x in t["partial_exits"]] == [0.05, 0.02]      # 0.05 × 0.5 = 0.025 → 0.02
    assert [x["lots_after"] for x in t["partial_exits"]] == [0.05, 0.03]
    assert t["exit_lots"] == 0.03 and t["lots"] == 0.1


def test_partial_float_floor_tolerance():
    d = m1()
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close(fraction=0.7)}))
    assert t["partial_exits"][0]["lots"] == 0.07                       # 0.1 × 0.7 = 0.06999999999999999


def test_partial_below_min_lot_rejected_position_unchanged():
    d = m1()
    r = run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close(fraction=0.5)},
            sizing=Sizing("fixed", lots=0.01))
    t = one(r)
    assert "partial_exits" not in t and t["lots"] == 0.01 and t["exit_reason"] == "end_of_data"
    (rj,) = r.rejects
    assert rj["kind"] == "close" and rj["bar_time"] == U("10:10") and "低於最小手" in rj["reason"]


def test_partial_remainder_below_min_lot_closes_all():
    spec = {**SPEC, "min_lot": 0.05}
    d = m1({10: (1.1010,) * 4})
    r = run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close(fraction=0.6)}, spec=spec)
    t = one(r)
    assert t["exit_reason"] == "signal_close" and t["exit_time"] == U("10:10")
    assert t["exit_fraction"] == 0.6 and "partial_exits" not in t and t["lots"] == 0.1
    assert t["pnl_usd"] == A(8.0) and not r.rejects


def test_close_fraction_one_is_plain_close():
    d = m1({10: (1.1010,) * 4})
    a = one(run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close()}))
    b = one(run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close(fraction=1.0)}))
    assert a == b and "exit_fraction" not in a and "partial_exits" not in a


@pytest.mark.parametrize("bad", [0, -0.1, 1.5, float("nan"), True, "0.5"])
def test_close_fraction_validation(bad):
    with pytest.raises(ValueError, match="平倉比例"):
        Close(fraction=bad)


# ══════════ 2. 已平倉列表 ══════════

def test_closed_trades_visible_only_after_exit_bar_closes():
    d = m1({7: (1.1000, 1.1015, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): Open("long", stop=1.0990, target=1.1010),
                U("10:10"): Open("short", stop=1.1050), U("10:15"): Close(reason="走")})
    seen = r.script.seen
    assert seen[U("10:05")]["closed"] == ()
    (c,) = seen[U("10:10")]["closed"]                          # 10:07 止盈，10:10 判定時已可見
    assert c.trade_id == 1 and c.direction == "long" and c.exit_reason == "target"
    assert c.exit_time == U("10:07") and c.exit_price == A(1.1010) and c.entry_price == A(1.1002)
    assert c.lots == 0.1 and c.pnl_pips == A(8) and c.pnl_usd == A(8) and c.partial_exits == ()
    assert c.signal_time == U("10:05") and c.entry_time == U("10:05")
    assert len(seen[U("10:15")]["closed"]) == 1                # 10:15 發的平倉在 10:15 那根成交，此刻還看不到
    assert len(seen[U("10:20")]["closed"]) == 2
    c2 = seen[U("10:20")]["closed"][1]
    assert c2.exit_reason == "signal_close" and c2.exit_time == U("10:15") and c2.direction == "short"
    with pytest.raises(Exception):
        c2.pnl_usd = 0                                       # 只讀


def test_closed_trades_carry_partials_and_net_amount():
    d = m1({10: (1.1020,) * 4, 15: (1.1010,) * 4})
    r = run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close(fraction=0.5),
                U("10:15"): Close()})
    (c,) = r.script.seen[U("10:20")]["closed"]
    assert c.pnl_usd == A(9.0 + 4.0) and len(c.partial_exits) == 1 and c.partial_exits[0].lots == 0.05
    assert c.exit_price == A(1.1010) and c.lots == 0.1


# ══════════ 3. 取消止盈 ══════════

def test_modify_clear_target():
    d = m1({12: (1.1000, 1.1015, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1010), U("10:10"): Modify(clear_target=True)})
    t = one(r)
    assert t["exit_reason"] == "end_of_data" and t["target"] is None and t["initial_target"] == A(1.1010)
    assert t["modifications"] == [{"signal_time": U("10:10"), "time": U("10:10"), "field": "target",
                                   "old": 1.1010, "new": None}]
    assert r.script.seen[U("10:15")]["position"].target is None
    # 對照：不取消時 10:12 止盈
    t0 = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1010)}))
    assert t0["exit_reason"] == "target" and t0["exit_time"] == U("10:12")


def test_modify_stop_and_clear_target_together_and_noop():
    d = m1()
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1100),
                    U("10:10"): Modify(stop=1.0960, clear_target=True), U("10:15"): Modify(clear_target=True)}))
    assert [(m["field"], m["new"]) for m in t["modifications"]] == [("stop", 1.0960), ("target", None)]
    assert t["stop"] == 1.0960 and t["target"] is None


@pytest.mark.parametrize("direction,initial,valid,invalid,target", [
    ("long", 1.0950, 1.0990, 1.1000, 1.1100),
    ("short", 1.1050, 1.1010, 1.1002, 1.0900),
])
def test_modify_stop_directional_validation(direction, initial, valid, invalid, target, caplog):
    d = m1()
    valid_trade = one(run(d, {U("10:05"): Open(direction, stop=initial),
                              U("10:10"): Modify(stop=valid)}))
    assert valid_trade["stop"] == valid
    assert [m["new"] for m in valid_trade["modifications"] if m["field"] == "stop"] == [valid]

    with caplog.at_level("WARNING", logger="fx.backtest.engine"):
        invalid_trade = one(run(d, {U("10:05"): Open(direction, stop=initial, target=target),
                                    U("10:10"): Modify(stop=invalid, clear_target=True)}))
    assert invalid_trade["stop"] == initial
    assert invalid_trade["target"] is None
    assert not [m for m in invalid_trade["modifications"] if m["field"] == "stop"]
    assert "Ignoring invalid stop modification" in caplog.text


def test_modify_stop_to_breakeven_after_price_moves_in_favor():
    # Long entry is ask=1.1002; at the modification fill, executable bid is 1.1012.
    d = m1({10: (1.1012, 1.1012, 1.1012, 1.1012)})
    trade = one(run(d, {U("10:05"): Open("long", stop=1.0950),
                        U("10:10"): Modify(stop=1.1002)}))
    assert trade["stop"] == 1.1002
    assert [m["new"] for m in trade["modifications"] if m["field"] == "stop"] == [1.1002]


def test_modify_clear_target_validation():
    with pytest.raises(ValueError, match="取消止盈"):
        Modify(target=1.2, clear_target=True)
    with pytest.raises(ValueError, match="至少"):
        Modify()
    with pytest.raises(ValueError, match="clear_target"):
        Modify(clear_target=1)
    assert Modify(clear_target=True).target is None and Modify(target=1.2).clear_target is False


# ══════════ 4. 掛單 ══════════

def order(kind="stop", direction="long", price=1.1010, stop=1.0990, **kw):
    return PlaceOrder(kind, direction, price, stop, **kw)


def test_buy_stop_intrabar_fills_at_order_price_not_before_activation():
    # 10:04 那根賣價高 1.1032 已越過 1.1010，但掛單 10:05 才生效，不算
    d = m1({4: (1.1000, 1.1030, 1.1000, 1.1000), 7: (1.1000, 1.1012, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): order(indicators={"k": 1})})
    t = one(r)
    assert t["entry_time"] == U("10:07") and t["entry_price"] == A(1.1010) and t["signal_time"] == U("10:05")
    assert t["entry_spread_pips"] == A(1.0) and t["slippage_pips"] == 0.0 and t["indicators"] == {"k": 1}
    eo = t["entry_order"]
    assert eo["kind"] == "stop" and eo["price"] == 1.1010 and eo["placed_time"] == U("10:05")
    assert eo["filled_at_open"] is False and eo["order_id"] == 1
    assert t["exit_reason"] == "end_of_data" and t["pnl_pips"] == A(-10) and t["pnl_usd"] == A(-10)
    (o,) = r.orders
    assert o["status"] == "filled" and o["end_time"] == U("10:07") and o["trade_id"] == 1
    assert r.script.seen[U("10:05")]["order"] is None


def test_buy_stop_gap_fills_at_open_plus_slippage():
    d = m1({7: (1.1020, 1.1025, 1.1018, 1.1020)})
    t = one(run(d, {U("10:05"): order()}, cost=CostModel(slippage_pips=0.5)))
    assert t["entry_time"] == U("10:07") and t["entry_price"] == A(1.1022 + 0.00005)
    assert t["entry_order"]["filled_at_open"] is True and t["slippage_pips"] == A(0.5)   # 數據結束強平不計滑點


def test_sell_stop_triggers_on_bid():
    d = m1({8: (1.1000, 1.1000, 1.0985, 1.0990)})
    t = one(run(d, {U("10:05"): order(direction="short", price=1.0990, stop=1.1010)}))
    assert t["entry_time"] == U("10:08") and t["entry_price"] == A(1.0990)
    assert t["exit_price"] == A(1.1002) and t["pnl_pips"] == A(-12)


def test_sell_stop_not_triggered_by_ask_side():
    # 賣價低 1.0992 碰到 1.0992，但空單 stop 看買價（低 1.0990 才算）
    d = m1({8: (1.1000, 1.1000, 1.0991, 1.0995)})
    r = run(d, {U("10:05"): order(direction="short", price=1.0990, stop=1.1010)})
    assert not r.trades and r.orders[0]["status"] == "end_of_data"


def test_buy_limit_intrabar_fills_at_limit_price_without_slippage():
    d = m1({8: (1.1000, 1.1000, 1.0985, 1.0995)})
    t = one(run(d, {U("10:05"): order("limit", price=1.0990, stop=1.0970)}, cost=CostModel(slippage_pips=0.5)))
    assert t["entry_time"] == U("10:08") and t["entry_price"] == A(1.0990)    # 賣價低 1.0987 ≤ 1.0990
    assert t["entry_order"]["filled_at_open"] is False and t["slippage_pips"] == A(0.0)   # limit 入場不計滑點，數據結束強平也不計


def test_buy_limit_gap_below_still_fills_at_limit_price():
    d = m1({8: (1.0980, 1.0985, 1.0975, 1.0980)})
    t = one(run(d, {U("10:05"): order("limit", price=1.0990, stop=1.0960)}))
    assert t["entry_price"] == A(1.0990) and t["entry_order"]["filled_at_open"] is True     # 不按更好的 1.0982


def test_sell_limit_triggers_on_bid_high():
    d = m1({9: (1.1000, 1.1012, 1.1000, 1.1005)})
    t = one(run(d, {U("10:05"): order("limit", "short", price=1.1010, stop=1.1030, target=1.0950)}))
    assert t["entry_time"] == U("10:09") and t["entry_price"] == A(1.1010)


def test_intrabar_fill_same_bar_stop_counts():
    d = m1({7: (1.1000, 1.1012, 1.0990, 1.1000)})
    t = one(run(d, {U("10:05"): order(stop=1.0995)}))
    assert t["entry_time"] == t["exit_time"] == U("10:07")
    assert t["exit_reason"] == "stop" and t["exit_price"] == A(1.0995) and t["pnl_pips"] == A(-15)
    assert t["mfe_pips"] == A(0) and t["mae_pips"] == A(15)    # 起點是成交價，不是那根開盤


def test_intrabar_fill_same_bar_target_ignored_then_next_bar():
    d = m1({7: (1.1000, 1.1015, 1.1000, 1.1000), 9: (1.1000, 1.1013, 1.1000, 1.1000)})
    t = one(run(d, {U("10:05"): order(target=1.1012)}))
    assert t["entry_time"] == U("10:07") and t["exit_reason"] == "target" and t["exit_time"] == U("10:09")


def test_intrabar_fill_same_bar_both_touched_is_stop():
    d = m1({7: (1.1000, 1.1015, 1.0985, 1.1000)})
    t = one(run(d, {U("10:05"): order(target=1.1012)}))
    assert t["exit_reason"] == "stop" and t["exit_time"] == U("10:07") and t["exit_price"] == A(1.0990)


def test_open_fill_same_bar_target_counts():
    d = m1({7: (1.1020, 1.1035, 1.1018, 1.1020)})
    t = one(run(d, {U("10:05"): order(target=1.1030)}))
    assert t["entry_price"] == A(1.1022) and t["exit_reason"] == "target" and t["exit_time"] == U("10:07")
    assert t["exit_price"] == A(1.1030)


def test_limit_open_fill_gap_through_stop_same_bar():
    """limit 開盤同時越過掛單價和止損：按開盤價入場、隨即按開盤價止損，只虧點差加滑點。"""
    d = m1({8: (1.0965, 1.0970, 1.0960, 1.0965)})
    r = run(d, {U("10:05"): order("limit", price=1.0990, stop=1.0970)}, sizing=Sizing("risk", risk_pct=1))
    t = one(r)
    assert t["entry_time"] == t["exit_time"] == U("10:08")
    assert t["entry_price"] == A(1.0967) and t["entry_order"]["filled_at_open"] is True
    assert t["exit_reason"] == "stop" and t["exit_price"] == A(1.0965) and t["pnl_pips"] == A(-2)
    assert t["lots"] == 0.5                                   # 手數按掛單價與止損的 20 點距離算
    t2 = one(run(d, {U("10:05"): order("limit", price=1.0990, stop=1.0970)}, cost=CostModel(slippage_pips=0.5)))
    assert t2["entry_price"] == A(1.0967) and t2["exit_price"] == A(1.0965 - 0.00005) and t2["pnl_pips"] == A(-2.5)


def test_short_limit_open_through_stop():
    d = m1({8: (1.1035, 1.1040, 1.1030, 1.1035)})
    t = one(run(d, {U("10:05"): order("limit", "short", price=1.1010, stop=1.1030)}))
    assert t["entry_price"] == A(1.1035) and t["exit_price"] == A(1.1037) and t["exit_reason"] == "stop"


def test_limit_open_better_but_not_through_stop_still_at_limit_price():
    d = m1({8: (1.0980, 1.0985, 1.0975, 1.0980)})
    t = one(run(d, {U("10:05"): order("limit", price=1.0990, stop=1.0950)}))
    assert t["entry_price"] == A(1.0990) and t["exit_reason"] == "end_of_data"


def test_expire_at_boundary():
    # 有效到 10:08：只查收盤不晚於 10:08 的 M1（10:05、10:06、10:07）
    ok = m1({7: (1.1000, 1.1012, 1.1000, 1.1000)})
    t = one(run(ok, {U("10:05"): order(expire_at=U("10:08"))}))
    assert t["entry_time"] == U("10:07")
    late = m1({8: (1.1000, 1.1012, 1.1000, 1.1000)})
    r = run(late, {U("10:05"): order(expire_at="2024-07-10 10:08")})
    assert not r.trades
    (o,) = r.orders
    assert o["status"] == "expired" and o["end_time"] == U("10:08")
    assert r.script.seen[U("10:10")]["order"] is None


def test_expire_at_before_activation_rejected():
    r = run(m1(), {U("10:05"): order(expire_at=U("10:05"))})
    (rj,) = r.rejects
    assert rj["kind"] == "order" and rj["bar_time"] == U("10:05") and "有效期" in rj["reason"] and not r.orders


def test_expire_bars_counts_decisions():
    hit9 = m1({9: (1.1000, 1.1012, 1.1000, 1.1000)})
    assert one(run(hit9, {U("10:05"): order(expire_bars=1)}))["entry_time"] == U("10:09")
    hit10 = m1({10: (1.1000, 1.1012, 1.1000, 1.1000)})
    r = run(hit10, {U("10:05"): order(expire_bars=1)})
    assert not r.trades and r.orders[0]["status"] == "expired" and r.orders[0]["end_time"] == U("10:10")
    r2 = run(m1(), {U("10:05"): order(expire_bars=2)})
    ov = r2.script.seen[U("10:10")]["order"]
    assert ov.bars_left == 1 and ov.kind == "stop" and ov.price == 1.1010 and ov.signal_time == U("10:05")
    assert r2.script.seen[U("10:15")]["order"] is None and r2.orders[0]["end_time"] == U("10:15")


def test_cancel_order():
    d = m1({10: (1.1000, 1.1012, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): order(), U("10:10"): CancelOrder(reason="不要了")})
    assert not r.trades
    (o,) = r.orders
    assert o["status"] == "cancelled" and o["end_time"] == U("10:10") and o["note"] == "不要了"
    assert o["end_signal_time"] == U("10:10")


def test_cancel_after_fill_rejected_and_cancel_without_order_rejected():
    d = m1({9: (1.1000, 1.1012, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): order(), U("10:10"): CancelOrder()})
    assert len(r.trades) == 1 and r.rejects[0]["kind"] == "cancel" and r.rejects[0]["reason"] == "沒有掛單"
    r2 = run(m1(), {U("10:05"): CancelOrder()})
    assert r2.rejects[0]["reason"] == "沒有掛單"


def test_new_order_replaces_working_order():
    d = m1({12: (1.1000, 1.1022, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): order(), U("10:10"): order(price=1.1020, stop=1.1000)})
    t = one(r)
    assert t["entry_price"] == A(1.1020) and t["entry_order"]["order_id"] == 2
    assert [(o["order_id"], o["status"]) for o in r.orders] == [(1, "replaced"), (2, "filled")]
    assert r.orders[0]["end_time"] == U("10:10")


def test_market_open_replaces_working_order():
    d = m1({12: (1.1000, 1.1022, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): order(), U("10:10"): Open("short", stop=1.1050)})
    t = one(r)
    assert t["direction"] == "short" and t["entry_time"] == U("10:10") and "entry_order" not in t
    assert r.orders[0]["status"] == "replaced"


def test_order_with_position_rejected_and_close_without_position_rejected():
    r = run(m1(), {U("10:05"): Open("long", stop=1.0950), U("10:10"): order()})
    assert r.rejects[0]["kind"] == "order" and r.rejects[0]["reason"] == "已有持倉" and not r.orders
    r2 = run(m1(), {U("10:05"): order(), U("10:10"): Close(), U("10:15"): Modify(stop=1.0)})
    assert [x["reason"] for x in r2.rejects] == ["無持倉", "無持倉"]
    assert r2.orders[0]["status"] == "end_of_data"


def test_order_size_reject_at_fill():
    d = m1({7: (1.1000, 1.1012, 1.1000, 1.1000)})
    r = run(d, {U("10:05"): order(stop=1.0000)}, sizing=Sizing("risk", risk_pct=0.001))
    assert not r.trades
    (rj,) = r.rejects
    assert rj["kind"] == "order" and rj["bar_time"] == U("10:07") and "低於最小手" in rj["reason"]
    assert r.orders[0]["status"] == "rejected"


def test_order_size_factor_and_risk_sizing_uses_fill_price():
    d = m1({7: (1.1000, 1.1012, 1.1000, 1.1000)})
    t = one(run(d, {U("10:05"): order(size_factor=0.5)}, sizing=Sizing("risk", risk_pct=1)))
    # 10000 × 1% ÷ (20 點 × 10 美元/點/手) = 0.5 手，再 × 0.5
    assert t["lots"] == 0.25 and t["size_factor"] == 0.5


def test_gap_past_target_rejected():
    d = m1({7: (1.1040, 1.1045, 1.1038, 1.1040)})
    r = run(d, {U("10:05"): order(target=1.1030)})
    assert not r.trades and "止盈" in r.rejects[0]["reason"] and r.orders[0]["status"] == "rejected"


@pytest.mark.parametrize("kw,msg", [
    ({"kind": "market"}, "掛單類型"), ({"stop": 1.1020}, "止損"), ({"target": 1.1000}, "止盈"),
    ({"expire_bars": 0}, "expire_bars"), ({"expire_bars": True}, "expire_bars"),
    ({"size_factor": 0}, "倉位比例"), ({"price": math.nan}, "掛單價"), ({"direction": "up"}, "方向"),
])
def test_order_validation(kw, msg):
    args = {"kind": "stop", "direction": "long", "price": 1.1010, "stop": 1.0990, **kw}
    with pytest.raises(ValueError, match=msg):
        PlaceOrder(**args)


def test_order_state_and_pending_in_final_state():
    r = run(m1(), {U("10:05"): order(expire_bars=5)})
    assert r.final_state["order"]["price"] == 1.1010 and r.final_state["order"]["bars_left"] == 2
    assert r.orders[0]["status"] == "end_of_data"
