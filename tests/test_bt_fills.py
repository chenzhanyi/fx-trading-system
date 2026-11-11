"""成交規則逐條：手算可驗的小例子。基準 bid=1.1000、ask=1.1002，判定週期 M5。"""
import pandas as pd
import pytest

from fx.backtest import Close, CostModel, Modify, Open, Sizing, run_backtest

from conftest import SPEC, SYNTH_SEGMENTS

U = lambda s: pd.Timestamp(f"2024-07-10 {s}", tz="UTC")  # noqa: E731


def m1(over=None, n=20, drop=(), base=1.1000, spread=0.0002, start="2024-07-10 10:00"):
    """over：{第幾分鐘: (bid o, h, l, c)}；其餘各分鐘四價皆為 base。"""
    over = over or {}
    rows = []
    for k, t in enumerate(pd.date_range(start, periods=n, freq="1min", tz="UTC")):
        if k in drop:
            continue
        o, h, lo, c = over.get(k, (base,) * 4)
        rows.append({"time": t, "bid_open": o, "bid_high": h, "bid_low": lo, "bid_close": c,
                     "ask_open": o + spread, "ask_high": h + spread, "ask_low": lo + spread,
                     "ask_close": c + spread, "volume": 1.0, "source": "archive"})
    return pd.DataFrame(rows)


class Script:
    """按預定時刻返回指令的策略。"""
    def __init__(self, plan):
        self.plan = {pd.Timestamp(k): v for k, v in plan.items()}
        self.seen = []

    def on_bar(self, ctx):
        self.seen.append(ctx.now)
        return self.plan.get(ctx.now)


def run(data, plan, **kw):
    kw.setdefault("sizing", Sizing("fixed", lots=0.1))
    return run_backtest(data, Script(plan), symbol="EURUSD", spec=SPEC, timeframe="M5",
                        segments=SYNTH_SEGMENTS, **kw)


def one(res):
    assert len(res.trades) == 1, res.rejects
    return res.trades[0]


# ---------- 入場：下一根 M1 開盤、選側 ----------

def test_long_fills_at_next_m1_ask_open_not_signal_close():
    d = m1({4: (1.1000, 1.1030, 1.1000, 1.1030), 5: (1.1010,) * 4})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950)}))
    assert t["signal_time"] == U("10:05") and t["entry_time"] == U("10:05")
    assert t["entry_price"] == pytest.approx(1.1012)          # 10:05 的 ask_open，不是 10:04 收盤
    assert t["exit_reason"] == "end_of_data"
    assert t["exit_price"] == pytest.approx(1.1000)           # 最後一根 bid_close
    assert t["exit_time"] == U("10:20")
    assert t["pnl_pips"] == pytest.approx(-12) and t["pnl_usd"] == pytest.approx(-12)


def test_short_fills_at_bid_open_and_force_closes_at_ask():
    d = m1({4: (1.1000, 1.1030, 1.1000, 1.1030), 5: (1.1010,) * 4})
    t = one(run(d, {U("10:05"): Open("short", stop=1.1100)}))
    assert t["entry_price"] == pytest.approx(1.1010)
    assert t["exit_price"] == pytest.approx(1.1002)           # 最後一根 ask_close
    assert t["pnl_pips"] == pytest.approx(8)


def test_entry_skips_missing_minutes():
    d = m1({9: (1.1020,) * 4}, drop=(5, 6, 7, 8))
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950)}))
    assert t["entry_time"] == U("10:09") and t["entry_price"] == pytest.approx(1.1022)


def test_entry_after_weekend():
    fri = m1(n=10, start="2024-07-12 20:50")
    sun = m1({0: (1.1050,) * 4}, n=10, start="2024-07-14 21:05")
    d = pd.concat([fri, sun], ignore_index=True)
    T = pd.Timestamp("2024-07-12 21:00", tz="UTC")
    t = one(run(d, {T: Open("long", stop=1.0950)}))
    assert t["entry_time"] == pd.Timestamp("2024-07-14 21:05", tz="UTC")
    assert t["entry_price"] == pytest.approx(1.1052)


# ---------- 止損止盈：選側 ----------

def test_long_stop_uses_bid_low():
    d = m1({7: (1.1000, 1.1000, 1.0991, 1.1000), 8: (1.1000, 1.1000, 1.0989, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0990)}))
    assert (t["exit_reason"], t["exit_time"]) == ("stop", U("10:08"))
    assert t["exit_price"] == pytest.approx(1.0990)


def test_long_target_uses_bid_high():
    d = m1({8: (1.1000, 1.1009, 1.1000, 1.1000), 9: (1.1000, 1.1010, 1.1000, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1010)}))
    assert (t["exit_reason"], t["exit_time"]) == ("target", U("10:09"))
    assert t["exit_price"] == pytest.approx(1.1010)


def test_short_stop_uses_ask_high():
    d = m1({7: (1.1000, 1.1009, 1.1000, 1.1000)})                # ask_high 1.1011
    t = one(run(d, {U("10:05"): Open("short", stop=1.1010)}))
    assert (t["exit_reason"], t["exit_time"]) == ("stop", U("10:07"))
    assert t["exit_price"] == pytest.approx(1.1010)


def test_short_target_uses_ask_low():
    d = m1({7: (1.1000, 1.1000, 1.0989, 1.1000), 8: (1.1000, 1.1000, 1.0988, 1.1000)})
    t = one(run(d, {U("10:05"): Open("short", stop=1.1100, target=1.0990)}))
    assert (t["exit_reason"], t["exit_time"]) == ("target", U("10:08"))
    assert t["exit_price"] == pytest.approx(1.0990)


def test_both_touched_same_bar_is_stop():
    d = m1({7: (1.1000, 1.1015, 1.0985, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0990, target=1.1010)}))
    assert t["exit_reason"] == "both_stop" and t["exit_price"] == pytest.approx(1.0990)


def test_both_touched_same_bar_short():
    d = m1({7: (1.1000, 1.1015, 1.0985, 1.1000)})
    t = one(run(d, {U("10:05"): Open("short", stop=1.1010, target=1.0990)}))
    assert t["exit_reason"] == "both_stop" and t["exit_price"] == pytest.approx(1.1010)


# ---------- 跳空 ----------

def test_gap_through_stop_fills_at_open_long():
    d = m1({7: (1.0980, 1.0985, 1.0975, 1.0980)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0990)}))
    assert t["exit_reason"] == "stop" and t["exit_price"] == pytest.approx(1.0980)


def test_gap_through_stop_fills_at_open_short():
    d = m1({7: (1.1020, 1.1025, 1.1018, 1.1020)})                # ask_open 1.1022
    t = one(run(d, {U("10:05"): Open("short", stop=1.1010)}))
    assert t["exit_reason"] == "stop" and t["exit_price"] == pytest.approx(1.1022)


def test_gap_through_target_fills_at_target():
    d = m1({7: (1.1020, 1.1025, 1.1018, 1.1020)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1010)}))
    assert t["exit_reason"] == "target" and t["exit_price"] == pytest.approx(1.1010)


def test_gap_through_target_short_fills_at_target():
    d = m1({7: (1.0980, 1.0985, 1.0975, 1.0980)})
    t = one(run(d, {U("10:05"): Open("short", stop=1.1050, target=1.0990)}))
    assert t["exit_reason"] == "target" and t["exit_price"] == pytest.approx(1.0990)


def test_stop_can_trigger_on_entry_bar():
    d = m1({5: (1.1000, 1.1000, 1.0985, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0990)}))
    assert (t["exit_reason"], t["exit_time"], t["entry_time"]) == ("stop", U("10:05"), U("10:05"))


def test_target_can_trigger_on_entry_bar():
    d = m1({5: (1.1000, 1.1020, 1.1000, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1010)}))
    assert (t["exit_reason"], t["exit_time"]) == ("target", U("10:05"))


# ---------- 市價平倉、改單 ----------

def test_signal_close_at_next_open_long():
    d = m1({9: (1.1000, 1.1030, 1.1000, 1.1030), 10: (1.1005,) * 4})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Close("x")}))
    assert (t["exit_reason"], t["exit_note"], t["exit_time"]) == ("signal_close", "x", U("10:10"))
    assert t["exit_signal_time"] == U("10:10")
    assert t["exit_price"] == pytest.approx(1.1005)


def test_signal_close_at_next_open_short():
    d = m1({10: (1.1005,) * 4})
    t = one(run(d, {U("10:05"): Open("short", stop=1.1050), U("10:10"): Close()}))
    assert t["exit_price"] == pytest.approx(1.1007)


def test_modify_effective_from_next_m1():
    d = m1({9: (1.1000, 1.1000, 1.0994, 1.1000), 10: (1.1000, 1.1000, 1.0994, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950), U("10:10"): Modify(stop=1.0995)}))
    assert (t["exit_reason"], t["exit_time"]) == ("stop", U("10:10"))   # 10:09 不算
    assert t["exit_price"] == pytest.approx(1.0995)
    assert t["initial_stop"] == 1.0950 and t["stop"] == 1.0995
    assert t["modifications"] == [{"signal_time": U("10:10"), "time": U("10:10"), "field": "stop",
                                   "old": 1.0950, "new": 1.0995}]


def test_modify_target_and_record_both():
    d = m1({12: (1.1000, 1.1006, 1.1000, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1050),
                    U("10:10"): Modify(stop=1.0960, target=1.1005)}))
    assert (t["exit_reason"], t["exit_time"]) == ("target", U("10:12"))
    assert [(m["field"], m["old"], m["new"]) for m in t["modifications"]] == [
        ("stop", 1.0950, 1.0960), ("target", 1.1050, 1.1005)]


# ---------- 一筆持倉、一張待成交、拒單 ----------

def test_second_open_rejected_while_in_position():
    res = run(m1(), {U("10:05"): Open("long", stop=1.0950), U("10:10"): Open("short", stop=1.1100)})
    assert len(res.trades) == 1
    assert [(r["kind"], r["reason"], r["signal_time"]) for r in res.rejects] == [
        ("open", "已有持倉", U("10:10"))]


def test_modify_or_close_without_position_rejected():
    res = run(m1(), {U("10:05"): Close(), U("10:10"): Modify(stop=1.0)})
    assert [r["reason"] for r in res.rejects] == ["無持倉", "無持倉"] and not res.trades


def test_stop_on_wrong_side_rejected():
    res = run(m1(), {U("10:05"): Open("long", stop=1.1005)})       # 成交價 1.1002
    assert not res.trades
    assert res.rejects[0]["bar_time"] == U("10:05") and "止損" in res.rejects[0]["reason"]


def test_open_requires_stop():
    with pytest.raises(ValueError):
        Open("long", stop=None)
    with pytest.raises(ValueError):
        Open("long", stop=float("nan"))


def test_pending_at_end_is_reported_not_filled():
    res = run(m1(n=10), {U("10:10"): Open("long", stop=1.0950)})
    assert not res.trades and res.final_state["pending"]["kind"] == "open"


# ---------- 成本模型與滑點 ----------

def test_cost_model_data_vs_fixed():
    d = m1(spread=0.0004)                                      # mid 1.1002
    a = one(run(d, {U("10:05"): Open("long", stop=1.0950)}))
    assert a["entry_price"] == pytest.approx(1.1004) and a["pnl_pips"] == pytest.approx(-4)
    assert a["entry_spread_pips"] == pytest.approx(2) and a["exit_spread_pips"] == pytest.approx(2)
    b = one(run(d, {U("10:05"): Open("long", stop=1.0950)}, cost=CostModel("fixed", spread_pips=1.0)))
    assert b["entry_price"] == pytest.approx(1.10025) and b["exit_price"] == pytest.approx(1.10015)
    assert b["pnl_pips"] == pytest.approx(-1) and b["cost_pips"] == pytest.approx(1)


def test_fixed_cost_requires_spread():
    with pytest.raises(ValueError):
        CostModel("fixed")


def test_slippage_on_market_entry_and_stop():
    d = m1({7: (1.1000, 1.1000, 1.0985, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0990)}, cost=CostModel(slippage_pips=0.5)))
    assert t["entry_price"] == pytest.approx(1.10025)
    assert t["exit_price"] == pytest.approx(1.09895)
    assert t["slippage_pips"] == pytest.approx(1.0) and t["slippage_usd"] == pytest.approx(1.0)


def test_slippage_on_gapped_stop_short():
    d = m1({7: (1.1020, 1.1025, 1.1018, 1.1020)})
    t = one(run(d, {U("10:05"): Open("short", stop=1.1010)}, cost=CostModel(slippage_pips=0.5)))
    assert t["entry_price"] == pytest.approx(1.09995)
    assert t["exit_price"] == pytest.approx(1.10225)


def test_slippage_on_market_close_not_on_target():
    d = m1({10: (1.1005,) * 4})
    t = one(run(d, {U("10:05"): Open("short", stop=1.1050), U("10:10"): Close()},
                cost=CostModel(slippage_pips=0.5)))
    assert t["exit_price"] == pytest.approx(1.10075)
    d = m1({7: (1.1000, 1.1020, 1.1000, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1010)},
                cost=CostModel(slippage_pips=0.5)))
    assert t["exit_price"] == pytest.approx(1.1010) and t["slippage_pips"] == pytest.approx(0.5)


# ---------- 手數 ----------

@pytest.mark.parametrize("stop,lots", [(1.0952, 0.2), (1.0969, 0.3), (1.0902, 0.1)])
def test_risk_sizing_floors_to_step(stop, lots):
    t = one(run(m1(), {U("10:05"): Open("long", stop=stop)}, sizing=Sizing("risk", risk_pct=1.0)))
    assert t["lots"] == lots


def test_risk_sizing_below_min_lot_rejected():
    res = run(m1(), {U("10:05"): Open("long", stop=1.0952)}, sizing=Sizing("risk", risk_pct=0.01))
    assert not res.trades
    assert res.rejects[0]["kind"] == "open" and "最小手" in res.rejects[0]["reason"]


def test_fixed_lots_floor():
    t = one(run(m1(), {U("10:05"): Open("long", stop=1.0950)}, sizing=Sizing("fixed", lots=0.105)))
    assert t["lots"] == 0.1


def test_risk_sizing_uses_balance_after_losses():
    d = m1({7: (1.1000, 1.1000, 1.0950, 1.1000)}, n=30)
    res = run(d, {U("10:05"): Open("long", stop=1.0952), U("10:15"): Open("long", stop=1.0952)},
              sizing=Sizing("risk", risk_pct=1.0))
    a, b = res.trades
    assert a["pnl_usd"] == pytest.approx(-100)
    assert b["lots"] == pytest.approx(0.19)                    # 9900 × 1% ÷ 500 = 0.198


def test_non_usd_quote_rejected():
    with pytest.raises(NotImplementedError):
        run_backtest(m1(), Script({}), symbol="EURJPY", spec={**SPEC, "quote_currency": "JPY"},
                     timeframe="M5", segments=SYNTH_SEGMENTS)
    with pytest.raises(ValueError):
        run_backtest(m1(), Script({}), symbol="X", spec={"pip_size": 0.0001}, timeframe="M5",
                     segments=SYNTH_SEGMENTS)


# ---------- 記帳 ----------

def test_pnl_cost_and_excursion():
    d = m1({7: (1.1000, 1.1012, 1.0995, 1.1000)})
    t = one(run(d, {U("10:05"): Open("long", stop=1.0950, target=1.1050, indicators={"a": 1.0})}))
    assert t["pnl_pips"] == pytest.approx(-2) and t["pnl_usd"] == pytest.approx(-2)
    assert t["mfe_pips"] == pytest.approx(10) and t["mae_pips"] == pytest.approx(7)
    assert t["cost_pips"] == pytest.approx(2) and t["cost_usd"] == pytest.approx(2)
    assert t["indicators"] == {"a": 1.0} and t["regime"] is None
    assert t["balance_after"] == pytest.approx(9998)


def test_excursion_on_stop_bar_counts_only_exit_price():
    d = m1({7: (1.1000, 1.1030, 1.0970, 1.1000)})               # 同根雙觸，止損 1.0990
    t = one(run(d, {U("10:05"): Open("long", stop=1.0990, target=1.1020)}))
    assert t["exit_reason"] == "both_stop"
    assert t["mae_pips"] == pytest.approx(12) and t["mfe_pips"] == pytest.approx(-2)


# ---------- 暖機 ----------

def test_warmup_data_visible_but_not_evaluated():
    seen_len = []

    class S(Script):
        def on_bar(self, ctx):
            seen_len.append(len(ctx.bars("M1", 100)))
            return super().on_bar(ctx)

    s = S({})
    run_backtest(m1(), s, symbol="EURUSD", spec=SPEC, timeframe="M5", start=U("10:10"),
                 segments=SYNTH_SEGMENTS)
    assert s.seen == [U("10:15"), U("10:20")] and seen_len == [15, 20]


def test_strategy_sees_exactly_what_closed_by_T():
    seen = []

    class S:
        def on_bar(self, ctx):
            seen.append((ctx.now, ctx.bars("M1", 1)["open_time"].iloc[-1], ctx.bars("M5", 1)["close_time"].iloc[-1]))

    run_backtest(m1(n=10), S(), symbol="EURUSD", spec=SPEC, timeframe="M5", segments=SYNTH_SEGMENTS)
    assert seen == [(U("10:05"), U("10:04"), U("10:05")), (U("10:10"), U("10:09"), U("10:10"))]
