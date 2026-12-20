import pandas as pd
import pytest

from fx.backtest import CostModel, Open, Sizing, run_backtest
from fx.external.fx_next_fill import RelativeOpen, run_fx_next_backtest
from fx.external.fx_next_costs import eurusd_swap_usd
from conftest import SPEC, SYNTH_SEGMENTS


class OneTrade:
    def __init__(self, entry):
        self.entry = entry

    def on_bar(self, ctx):
        if ctx.now == self.entry:
            return Open("long", stop=1.0990, target=1.1020)


def frame():
    times = pd.date_range("2024-07-10 10:00", periods=10, freq="min", tz="UTC")
    rows = []
    for i, t in enumerate(times):
        bid = 1.1000 if i != 7 else 1.1020
        rows.append({"time": t, "bid_open": bid, "bid_high": bid, "bid_low": bid, "bid_close": bid,
                     "ask_open": bid + .0001, "ask_high": bid + .0001,
                     "ask_low": bid + .0001, "ask_close": bid + .0001, "volume": 1.0})
    return pd.DataFrame(rows)


def test_fx_next_preserves_bid_and_widens_only_ask_and_settles_slippage():
    entry = pd.Timestamp("2024-07-10 10:05", tz="UTC")
    res = run_fx_next_backtest(frame(), OneTrade(entry), symbol="EURUSD", spec=SPEC, timeframe="M5",
                               segments=SYNTH_SEGMENTS, sizing=Sizing("fixed", lots=0.1),
                               cost=CostModel(mode="data", spread_floor_pips=2.0))
    t = res.trades[0]
    assert t["entry_price"] == pytest.approx(1.1002)
    assert t["exit_price"] == pytest.approx(1.1020)
    assert t["slippage_pips"] == pytest.approx(0.4)
    assert t["spread_cost_usd"] == pytest.approx(0)
    assert t["pnl_usd"] == pytest.approx(17.6)  # +18 pips less 0.4 pip x $1/pip
    assert t["net_r"] == pytest.approx(17.6 / 12)
    assert res.params["fill_mode"] == "fx-next"


def test_double_tier_adds_exit_quote_topup_to_ledger():
    entry = pd.Timestamp("2024-07-10 10:05", tz="UTC")
    res = run_fx_next_backtest(frame(), OneTrade(entry), symbol="EURUSD", spec=SPEC, timeframe="M5",
                               segments=SYNTH_SEGMENTS, sizing=Sizing("fixed", lots=0.1),
                               cost=CostModel(mode="data", spread_floor_pips=2.0), fx_next_tier="double")
    t = res.trades[0]
    assert t["extra_spread_cost_pips"] == pytest.approx(2.0)
    assert t["slippage_pips"] == pytest.approx(0.8)
    assert t["pnl_usd"] == pytest.approx(15.2)
    assert t["net_r"] == pytest.approx(15.2 / 12)


def test_eurusd_swap_uses_ny_roll_and_triples_wednesday():
    # Jan 29, 2020 17:00 New York is Wednesday; one lot is 100 x 1,000 EUR.
    result, nights = eurusd_swap_usd(-1, 0.1, 100000,
        pd.Timestamp("2020-01-29 16:00", tz="America/New_York"),
        pd.Timestamp("2020-01-30 16:00", tz="America/New_York"))
    assert nights == 3
    assert result == pytest.approx(0.17364)


def test_eurusd_swap_excludes_roll_at_entry_and_includes_roll_at_exit():
    result, nights = eurusd_swap_usd(1, 0.1, 100000,
        pd.Timestamp("2020-01-13 17:00", tz="America/New_York"),
        pd.Timestamp("2020-01-13 18:00", tz="America/New_York"))
    assert nights == 0 and result == 0
    result, nights = eurusd_swap_usd(1, 0.1, 100000,
        pd.Timestamp("2020-01-13 16:00", tz="America/New_York"),
        pd.Timestamp("2020-01-13 17:00", tz="America/New_York"))
    assert nights == 1
    assert result == pytest.approx(-0.38403)


# ── 自 test_bt_fills 移來：相對止損止盈（RelativeOpen 只在 fx-next 相容後端） ──
from fx.backtest import Close, Modify, PlaceOrder
from fx.backtest.strategy import CancelOrder
from test_bt_fills import U, Script, m1


def run_fx(data, plan, **kw):
    kw.setdefault("sizing", Sizing("fixed", lots=0.1))
    kw.setdefault("cost", CostModel(mode="data", spread_floor_pips=2.0))
    return run_fx_next_backtest(data, Script(plan), symbol="EURUSD", spec=SPEC, timeframe="M5",
                                segments=SYNTH_SEGMENTS, **kw)


@pytest.mark.parametrize(("direction", "expected_entry", "expected_stop", "expected_target"), [
    ("long", 1.1002, 1.0992, 1.1017),
    ("short", 1.1000, 1.1010, 1.0985),
])
def test_relative_distances_anchor_to_actual_fill(direction, expected_entry, expected_stop, expected_target):
    data = m1(n=10)
    result = run_fx(data, {U("10:05"): RelativeOpen(direction, stop_distance=0.001, target_distance=0.0015)},
                    cost=CostModel(mode="data", slippage_pips=0.5), snapshots=[U("10:05")])
    pending = result.snapshots[U("10:05")]["pending"]
    assert pending["kind"] == "open"
    assert pending["stop_distance"] == pytest.approx(0.001)
    assert pending["target_distance"] == pytest.approx(0.0015)
    state = result.final_state["position"]
    assert state["entry_price"] == pytest.approx(expected_entry)      # fx-next 成交價不加滑點
    assert state["stop"] == pytest.approx(expected_stop)
    assert state["target"] == pytest.approx(expected_target)
    t = result.trades[0]
    assert t["initial_stop"] == pytest.approx(expected_stop) and t["exit_reason"] == "end_of_data"


@pytest.mark.parametrize("kwargs", [
    {}, {"stop_distance": None}, {"stop_distance": 0}, {"stop_distance": True},
    {"stop_distance": float("inf")}, {"stop_distance": float("nan")}, {"stop_distance": "x"},
    {"target_distance": 0.1}, {"stop_distance": 0.1, "target_distance": -1},
    {"stop_distance": 0.1, "size_factor": 0},
])
def test_relative_open_requires_valid_positive_distances(kwargs):
    with pytest.raises((ValueError, TypeError)):
        RelativeOpen("long", **kwargs)


def test_local_engine_does_not_accept_relative_open():
    with pytest.raises(TypeError, match="未知指令"):
        run_backtest(m1(n=10), Script({U("10:05"): RelativeOpen("long", stop_distance=0.001)}),
                     symbol="EURUSD", spec=SPEC, timeframe="M5", segments=SYNTH_SEGMENTS,
                     sizing=Sizing("fixed", lots=0.1))
    with pytest.raises(TypeError):
        Open("long", stop_distance=0.001)                # 本機 Open 沒有相對欄位


def test_fx_next_rejects_modify_pending_orders_and_partial_close():
    plan = {U("10:05"): Open("long", stop=1.0990),
            U("10:10"): Modify(stop=1.0995),
            U("10:15"): Close(fraction=0.5)}
    res = run_fx(m1(n=30), plan)
    reasons = [r["reason"] for r in res.rejects]
    assert reasons == ["fx-next pilot 暫不支援改單或掛單語義", "fx-next pilot 暫不支援分批平倉"]
    assert res.trades[0]["stop"] == pytest.approx(1.0990) and res.trades[0]["modifications"] == []
    res = run_fx(m1(n=20), {U("10:05"): PlaceOrder("limit", "long", 1.0995, stop=1.0990),
                            U("10:10"): CancelOrder()})
    assert [r["kind"] for r in res.rejects] == ["order", "cancel"]
    assert all(r["reason"] == "fx-next pilot 暫不支援改單或掛單語義" for r in res.rejects)
    assert res.trades == [] and res.orders == []


def test_fx_next_signal_close_settles_slippage_without_price_slip():
    res = run_fx(m1(n=20), {U("10:05"): Open("short", stop=1.1100), U("10:10"): Close()})
    t = res.trades[0]
    assert t["entry_price"] == pytest.approx(1.1000) and t["exit_price"] == pytest.approx(1.1002)
    assert t["exit_reason"] == "signal_close"
    assert t["entry_spread_pips"] == 0 and t["exit_spread_pips"] == 0
    assert t["slippage_pips"] == pytest.approx(0.4)
    assert t["pnl_pips"] == pytest.approx(-2.4)


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"symbol": "GBPUSD"}, "只支援 EURUSD"),
    ({"cost": CostModel(mode="data", spread_floor_pips=1.0)}, "固定為 2 pip"),
    ({"cost": CostModel(mode="fixed", spread_pips=1.0)}, "mode='data'"),
    ({"fx_next_tier": "triple"}, "normal 或 double"),
])
def test_fx_next_guards(kwargs, message):
    kw = {"symbol": "EURUSD", "cost": CostModel(mode="data", spread_floor_pips=2.0), **kwargs}
    with pytest.raises(ValueError, match=message):
        run_fx_next_backtest(m1(n=10), Script({}), spec=SPEC, timeframe="M5", segments=SYNTH_SEGMENTS,
                             sizing=Sizing("fixed", lots=0.1), **kw)


def test_fx_next_params_record_mode_and_local_params_do_not():
    res = run_fx(m1(n=10), {})
    assert res.params["fill_mode"] == "fx-next" and res.params["fx_next_slippage_per_side_pips"] == 0.2
    local = run_backtest(m1(n=10), Script({}), symbol="EURUSD", spec=SPEC, timeframe="M5",
                         segments=SYNTH_SEGMENTS, sizing=Sizing("fixed", lots=0.1))
    assert not any(k.startswith("fx_next") or k == "fill_mode" for k in local.params)



@pytest.mark.parametrize("lots,commission,tier", [(0.1, 0, "normal"), (0.3, 2, "double")])
def test_overnight_swap_is_counted_once_in_trade_and_summary(lots, commission, tier):
    from fx.backtest.ledger import summarize
    data = pd.concat([frame().iloc[:4], frame()], ignore_index=True)
    data.time = pd.date_range("2024-07-09 20:50", periods=len(data), freq="min", tz="UTC")
    entry = pd.Timestamp("2024-07-09 20:55", tz="UTC")
    result = run_fx_next_backtest(data, OneTrade(entry), symbol="EURUSD", spec=SPEC, timeframe="M5",
                                  segments=SYNTH_SEGMENTS, sizing=Sizing("fixed", lots=lots),
                                  cost=CostModel(mode="data", spread_floor_pips=2, commission_usd_per_lot=commission),
                                  fx_next_tier=tier)
    t = result.trades[0]
    assert t["swap_nights"] == 1 and t["swap_usd"] != 0
    expected = t["spread_cost_usd"] + t["slippage_usd"] + commission * lots - t["swap_usd"]
    assert t["cost_usd"] == pytest.approx(expected)
    assert t["cost_pips"] * SPEC["pip_size"] * SPEC["contract_size"] * lots == pytest.approx(expected)
    assert summarize(result.trades, 10000)["cost_usd"]["total"] == pytest.approx(expected)
    assert t["pnl_usd"] == pytest.approx((t["exit_price"] - t["entry_price"]) * SPEC["contract_size"] * lots - expected)
