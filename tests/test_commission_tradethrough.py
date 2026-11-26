"""Regression coverage for round-trip commission and trade-through execution."""
import json

import pandas as pd
import pytest

from fx.backtest import Close, CostModel, Open, PlaceOrder, Sizing, run_backtest
from fx.data import config
from fx.shadow.execution import ForwardExecution
from fx.shadow.runner import register
from fx import cli as backtest_cli

from conftest import SPEC, SYNTH_SEGMENTS
from test_bt_fills import Script, m1, one, run, U
from fx.backtest.ledger import _jsonable


def wire(value):
    """Serialize ledger values using the same timestamp normalization as production."""
    return json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":")).encode()


def run_with_spec(data, plan, spec, **kwargs):
    kwargs.setdefault("sizing", Sizing("fixed", lots=0.1))
    return run_backtest(data, Script(plan), symbol="EURUSD", spec=spec, timeframe="M5",
                        segments=SYNTH_SEGMENTS, **kwargs)


def contains_key(value, key):
    if isinstance(value, dict):
        return key in value or any(contains_key(v, key) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_key(v, key) for v in value)
    return False


def test_cost_model_defaults_validation_and_legacy_positional_calls():
    assert CostModel().commission_usd_per_lot == 0
    assert CostModel().trade_through_pips == 0
    assert CostModel("fixed", 1.2, 0.3).commission_usd_per_lot == 0
    assert CostModel("fixed", 1.2, 0.3).trade_through_pips == 0
    assert CostModel("fixed", 1.2, 0.3, 4, 2).commission_usd_per_lot == 4
    for kwargs in ({"commission_usd_per_lot": -0.01}, {"trade_through_pips": -0.01},
                   {"commission_usd_per_lot": float("nan")}, {"trade_through_pips": float("inf")}):
        with pytest.raises(ValueError):
            CostModel(**kwargs)


def test_omitted_and_explicit_zero_options_keep_legacy_ledgers_byte_identical():
    cases = [
        (m1({7: (1.1000, 1.1010, 1.1000, 1.1000)}),
         {U("10:05"): Open("long", stop=1.0900, target=1.1010)}),
        (m1(), {U("10:05"): Open("long", stop=1.1010)}),  # rejected stop side
        (m1({6: (1.1000, 1.1000, 1.0980, 1.1000)}, n=16, spread=0),
         {U("10:05"): PlaceOrder("limit", "long", 1.0990, 1.0900)}),  # filled order
        (m1(n=16), {U("10:05"): Open("long", stop=1.0900),
                    U("10:10"): Close("partial", fraction=0.5)}),  # partial + EOD
    ]
    a = [run(d, plan) for d, plan in cases]
    b = [run(d, plan, cost=CostModel(commission_usd_per_lot=0, trade_through_pips=0))
         for d, plan in cases]
    for attr in ("trades", "rejects", "orders"):
        assert wire([row for res in a for row in getattr(res, attr)]) == \
               wire([row for res in b for row in getattr(res, attr)])
    assert b[0].trades[0]["exit_reason"] == "target"
    assert b[1].rejects
    assert b[2].orders[0]["status"] == "filled"
    assert b[3].trades[0]["exit_reason"] == "end_of_data"
    assert b[3].trades[0]["partial_exits"]
    assert not any(contains_key(getattr(res, attr), "commission_usd")
                   for res in b for attr in ("trades", "rejects", "orders"))


@pytest.mark.parametrize("direction", ["long", "short"])
def test_market_exit_commission_charged_per_exit_leg(direction, m1_factory):
    d = m1_factory(pd.date_range("2024-07-10 10:00", periods=11, freq="1min", tz="UTC"),
                   mids=[1.1] * 11, spread=0)
    if direction == "long":
        plan = {U("10:05"): Open("long", stop=1.09), U("10:10"): Close("flat")}
    else:
        plan = {U("10:05"): Open("short", stop=1.11), U("10:10"): Close("flat")}
    res = run(d, plan, cost=CostModel(commission_usd_per_lot=5))
    t = one(res)
    # The $5/lot round-trip charge is $0.50 for this 0.1-lot exit.
    assert t["commission_usd"] == pytest.approx(0.5)
    expected_net = -0.5
    expected_balance = 9999.5
    assert t["pnl_usd"] == pytest.approx(expected_net)
    assert t["pnl_pips"] == pytest.approx(expected_net)
    assert t["cost_pips"] == pytest.approx(0.5)
    assert t["cost_usd"] == pytest.approx(0.5)
    assert t["balance_after"] == pytest.approx(expected_balance)


def test_partial_and_end_of_data_charge_commission_on_each_piece():
    d = m1(n=16)
    plan = {U("10:05"): Open("long", stop=1.09),
            U("10:10"): Close("partial", fraction=0.5)}
    result = run(d, plan, cost=CostModel(commission_usd_per_lot=5))
    t = one(result)
    assert t["exit_reason"] == "end_of_data"
    assert len(t["partial_exits"]) == 1
    assert t["partial_exits"][0]["commission_usd"] == pytest.approx(0.25)
    assert t["partial_exits"][0]["pnl_usd"] == pytest.approx(-1.25)
    assert t["partial_exits"][0]["pnl_pips"] == pytest.approx(-2.5)
    assert t["partial_exits"][0]["cost_usd"] == pytest.approx(1.25)
    assert t["partial_exits"][0]["cost_pips"] == pytest.approx(2.5)
    assert t["partial_exits"][0]["balance_after"] == pytest.approx(9998.75)
    assert t["commission_usd"] == pytest.approx(0.5)
    assert t["pnl_usd"] == pytest.approx(-2.5)
    assert t["pnl_pips"] == pytest.approx(-2.5)
    assert t["cost_pips"] == pytest.approx(2.5)
    assert t["cost_usd"] == pytest.approx(2.5)
    assert t["balance_after"] == pytest.approx(9997.5)
    assert result.balance == pytest.approx(9997.5)


def test_simple_end_of_data_exit_reports_net_values():
    t = one(run(m1(n=6), {U("10:05"): Open("long", stop=1.09)},
                cost=CostModel(commission_usd_per_lot=5)))
    assert t["exit_reason"] == "end_of_data"
    assert t["pnl_usd"] == pytest.approx(-2.5)
    assert t["pnl_pips"] == pytest.approx(-2.5)
    assert t["cost_usd"] == pytest.approx(2.5)
    assert t["cost_pips"] == pytest.approx(2.5)
    assert t["commission_usd"] == pytest.approx(0.5)
    assert t["balance_after"] == pytest.approx(9997.5)


def test_partial_then_ordinary_full_exit_charges_each_exit_leg():
    plan = {U("10:05"): Open("long", stop=1.09),
            U("10:10"): Close("partial", fraction=0.5), U("10:15"): Close("flat")}
    t = one(run(m1(n=16), plan, cost=CostModel(commission_usd_per_lot=5)))
    assert t["exit_reason"] == "signal_close"
    assert t["partial_exits"][0]["commission_usd"] == pytest.approx(0.25)
    assert t["commission_usd"] == pytest.approx(0.5)
    assert t["pnl_usd"] == pytest.approx(-2.5)
    assert t["pnl_pips"] == pytest.approx(-2.5)
    assert t["balance_after"] == pytest.approx(9997.5)


@pytest.mark.parametrize("direction", ["long", "short"])
def test_stop_orders_and_stop_loss_are_not_delayed_by_trade_through_setting(direction):
    trigger, stop = ((1.1010, 1.0990) if direction == "long" else (1.0990, 1.1010))
    # Entry gets only an exact trigger touch; the stop is touched exactly on
    # the next M1 bar. Separate bars also exercise the normal position scan.
    if direction == "long":
        bars = {6: (1.1000, trigger, 1.1000, 1.1000),
                7: (1.1000, 1.1000, stop, 1.1000)}
    else:
        bars = {6: (1.1000, 1.1000, trigger, 1.1000),
                7: (1.1000, stop, 1.1000, 1.1000)}
    d = m1(bars, spread=0)
    ins = PlaceOrder("stop", direction, trigger, stop)
    result = run(d, {U("10:05"): ins}, cost=CostModel(trade_through_pips=5))
    t = one(result)
    assert result.orders[0]["status"] == "filled"
    assert result.orders[0]["end_time"] == U("10:06")
    assert t["entry_time"] == U("10:06")
    assert t["entry_order"]["filled_at_open"] is False
    assert t["entry_order"]["price"] == pytest.approx(trigger)
    assert t["entry_price"] == pytest.approx(trigger)
    assert t["exit_reason"] == "stop"
    assert t["exit_time"] == U("10:07")
    assert t["exit_price"] == pytest.approx(stop)


@pytest.mark.parametrize("direction", ["long", "short"])
def test_both_stop_same_bar_remains_stop_priority_with_trade_through(direction):
    d = m1({7: (1.1000, 1.1015, 1.0985, 1.1000)})
    ins = (Open("long", stop=1.0990, target=1.1010) if direction == "long"
           else Open("short", stop=1.1010, target=1.0990))
    t = one(run(d, {U("10:05"): ins}, cost=CostModel(trade_through_pips=3)))
    assert t["exit_reason"] == "both_stop"


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("beyond", [0.0, 2.0])
def test_target_requires_trade_through_then_fills_at_target(direction, beyond):
    # Reaching target alone is insufficient; equality with the threshold qualifies.
    high = 1.1010 + beyond * 0.0001
    low = 1.0990 - beyond * 0.0001
    d = m1({7: (1.1000, high, low, 1.1000)}, spread=0)
    ins = (Open("long", stop=1.0900, target=1.1010) if direction == "long"
           else Open("short", stop=1.1100, target=1.0990))
    res = run(d, {U("10:05"): ins}, cost=CostModel(trade_through_pips=2))
    if beyond == 0.0:
        t = one(res)
        assert t["exit_reason"] == "end_of_data"
    else:
        t = one(res)
        assert t["exit_reason"] == "target"
        assert t["exit_price"] == pytest.approx(1.1010 if direction == "long" else 1.0990)


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("beyond", [0.0, 2.0])
def test_limit_order_requires_trade_through_but_keeps_limit_fill_price(direction, beyond):
    # Long limits qualify on ask_low; short limits qualify on bid_high.
    low = 1.0990 - beyond * 0.0001
    high = 1.1010 + beyond * 0.0001
    d = m1({6: (1.1000, high, low, 1.1000)}, n=10, spread=0)
    ins = (PlaceOrder("limit", "long", 1.0990, 1.0900) if direction == "long"
           else PlaceOrder("limit", "short", 1.1010, 1.1100))
    res = run(d, {U("10:05"): ins}, cost=CostModel(trade_through_pips=2))
    if beyond == 0.0:
        assert not res.trades
        assert res.orders[0]["status"] == "end_of_data"
    else:
        t = one(res)
        assert t["entry_price"] == pytest.approx(1.0990 if direction == "long" else 1.1010)


@pytest.mark.parametrize("direction", ["long", "short"])
def test_limit_open_already_beyond_trade_through_still_fills_at_limit(direction):
    low, high = ((1.0980, 1.1000) if direction == "long" else (1.1000, 1.1020))
    d = m1({6: (1.0980 if direction == "long" else 1.1020, high, low,
                1.0980 if direction == "long" else 1.1020)}, n=10, spread=0)
    ins = (PlaceOrder("limit", "long", 1.0990, 1.0900) if direction == "long"
           else PlaceOrder("limit", "short", 1.1010, 1.1100))
    t = one(run(d, {U("10:05"): ins}, cost=CostModel(trade_through_pips=5)))
    assert t["entry_order"]["filled_at_open"]
    assert t["entry_price"] == pytest.approx(1.0990 if direction == "long" else 1.1010)


@pytest.mark.parametrize("direction", ["long", "short"])
def test_limit_open_improvement_short_of_threshold_waits_for_intra_bar_fill(direction):
    # The opening quote improves the limit by 1 pip, short of the 2-pip
    # requirement. Later in this same M1 bar price reaches both the entry
    # threshold and target threshold; the target scan must wait until next bar.
    if direction == "long":
        bars = {6: (1.0989, 1.1013, 1.0987, 1.1000)}
        target = 1.1010
        expected_entry = 1.0990
    else:
        bars = {6: (1.1011, 1.1013, 1.0987, 1.1000)}
        target = 1.0990
        expected_entry = 1.1010
    ins = PlaceOrder("limit", direction, expected_entry,
                     1.0900 if direction == "long" else 1.1100, target)
    d = m1(bars, n=10, spread=0)
    res = run(d, {U("10:05"): ins}, cost=CostModel(trade_through_pips=2))
    t = one(res)
    assert res.orders[0]["end_time"] == U("10:06")
    assert t["entry_time"] == U("10:06")
    order = t["entry_order"]
    assert order["filled_at_open"] is False
    assert order["price"] == pytest.approx(expected_entry)
    assert t["entry_price"] == pytest.approx(expected_entry)
    assert t["exit_reason"] == "end_of_data"
    assert t["exit_time"] == U("10:10")


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("reached,expected", [(True, "target"), (False, "end_of_data")])
@pytest.mark.parametrize("digits", [None, 5])
def test_eurusd_tp_threshold_uses_literal_tick_values(direction, reached, expected, digits):
    # Literal 5-digit quotes: 0.5 pip is exactly 0.00005. EURUSD spec pip is 0.0001.
    if direction == "long":
        quote = 1.10005 if reached else 1.10004  # bid high
        d = m1({6: (1.09900, quote, 1.09900, 1.09900)}, base=1.09900, spread=0)
        ins = Open("long", stop=1.09000, target=1.10000)
    else:
        ask_low = 1.09995 if reached else 1.09996
        d = m1({6: (1.10100, 1.10100, ask_low, 1.10100)}, base=1.10100, spread=0)
        ins = Open("short", stop=1.11000, target=1.10000)
    spec = dict(SPEC)
    if digits is not None:
        spec["digits"] = digits
    t = one(run_with_spec(d, {U("10:05"): ins}, spec,
                          cost=CostModel(trade_through_pips=0.5)))
    assert t["exit_reason"] == expected


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("opening", [False, True])
@pytest.mark.parametrize("reached", [True, False])
def test_eurusd_limit_trade_through_exact_threshold_and_one_tick_short(direction, opening, reached):
    # Long limit threshold is ask <= 1.09995; short is bid >= 1.10005.
    px = 1.10000
    threshold_quote = 1.09995 if direction == "long" else 1.10005
    short_quote = 1.09996 if direction == "long" else 1.10004
    quote = threshold_quote if reached else short_quote
    # Literal overrides in the M1 fixture keep each trigger's timestamp explicit.
    bars = {}
    if opening:
        op = quote
        hi, lo = ((px, threshold_quote) if direction == "long"
                  else (threshold_quote, px))
        if reached:
            hi, lo = ((px, op) if direction == "long" else (op, px))
        bars[5] = (op, hi, lo, px)
    else:
        bars[5] = (px, px, px, px)
        hi, lo = ((px, quote) if direction == "long" else (quote, px))
        bars[6] = (px, hi, lo, px)
    d = m1(bars, spread=0)
    ins = (PlaceOrder("limit", direction, px, 1.09000 if direction == "long" else 1.11000))
    result = run_with_spec(d, {U("10:05"): ins}, dict(SPEC, digits=5),
                           cost=CostModel(trade_through_pips=0.5))
    if reached:
        t = one(result)
        assert t["entry_price"] == pytest.approx(px)
        assert t["entry_order"]["filled_at_open"] is opening
        expected_time = U("10:05") if opening else U("10:06")
        assert t["entry_time"] == expected_time
    elif opening:
        t = one(result)
        assert t["entry_order"]["filled_at_open"] is False
        assert t["entry_time"] == U("10:05")
    else:
        assert not result.trades
        assert result.orders[0]["status"] == "end_of_data"


@pytest.mark.parametrize("reached,expected", [(True, "target"), (False, "end_of_data")])
def test_xauusd_two_digit_tp_threshold_literal_pair(reached, expected):
    # XAUUSD uses two decimal digits; 5 pips at 0.01 is a literal $0.05 threshold.
    spec = {"pip_size": 0.01, "contract_size": 100, "min_lot": 0.01, "lot_step": 0.01,
            "quote_currency": "USD", "digits": 2, "tick_size": 0.01}
    quote = 2000.05 if reached else 2000.04
    d = m1({6: (1999.00, quote, 1999.00, 1999.00)}, base=1999.00, spread=0)
    result = run_backtest(d, Script({U("10:05"): Open("long", stop=1990.00, target=2000.00)}),
                          symbol="XAUUSD", spec=spec, timeframe="M5", segments=SYNTH_SEGMENTS,
                          cost=CostModel(trade_through_pips=5))
    assert one(result)["exit_reason"] == expected


@pytest.mark.parametrize("opening", [False, True])
@pytest.mark.parametrize("reached", [True, False])
def test_long_limit_half_pip_boundary_uses_computed_ask_with_one_point_spread(opening, reached):
    # limit 1.09908 - 0.5 pip = ask 1.09903, computed from bid + 0.00001.
    exact_bid = 1.09902
    bid = exact_bid if reached else exact_bid + 0.00001
    bars = ({5: (bid, 1.10000, bid, bid)} if opening else
            {5: (1.10000,) * 4, 6: (1.10000, 1.10000, bid, 1.10000)})
    d = m1(bars, n=10, spread=0.00001)
    ins = PlaceOrder("limit", "long", 1.09908, 1.09000)
    res = run_with_spec(d, {U("10:05"): ins}, config.symbol("EURUSD"),
                        cost=CostModel(trade_through_pips=0.5))
    if reached:
        t = one(res)
        assert t["entry_order"]["filled_at_open"] is opening
        assert t["entry_price"] == pytest.approx(1.09908)
    else:
        assert not res.trades
        assert res.orders[0]["status"] == "end_of_data"


@pytest.mark.parametrize("opening", [False, True])
@pytest.mark.parametrize("reached", [True, False])
def test_short_limit_half_pip_boundary_uses_bid_with_nonzero_spread(opening, reached):
    # short limit 1.10000 + 0.5 pip = bid 1.10005; ask is derived by spread.
    exact_bid = 1.10005
    bid = exact_bid if reached else exact_bid - 0.00001
    bars = ({5: (bid, bid, 1.10000, bid)} if opening else
            {5: (1.10000,) * 4, 6: (1.10000, bid, 1.10000, 1.10000)})
    d = m1(bars, n=10, spread=0.00001)
    ins = PlaceOrder("limit", "short", 1.10000, 1.11000)
    res = run_with_spec(d, {U("10:05"): ins}, config.symbol("EURUSD"),
                        cost=CostModel(trade_through_pips=0.5))
    if reached:
        t = one(res)
        assert t["entry_price"] == pytest.approx(1.10000)
        assert t["entry_order"]["filled_at_open"] is opening
    else:
        assert not res.trades
        assert res.orders[0]["status"] == "end_of_data"


@pytest.mark.parametrize("direction,reached", [("long", True), ("long", False),
                                                  ("short", True), ("short", False)])
def test_half_pip_take_profit_boundary_with_nonzero_spread(direction, reached):
    if direction == "long":
        # Bid high must reach target + 0.5 pip; ask high is bid + one point.
        target = 1.10008
        quote = 1.10013 if reached else 1.10012
        bars = {6: (1.10000, quote, 1.10000, 1.10000)}
        ins = Open("long", stop=1.09000, target=target)
    else:
        # Ask low must reach target - 0.5 pip; bid low is ask - one point.
        target = 1.09908
        bid_low = 1.09902 if reached else 1.09903
        bars = {6: (1.10000, 1.10000, bid_low, 1.10000)}
        ins = Open("short", stop=1.11000, target=target)
    d = m1(bars, base=1.10000, spread=0.00001)
    res = run_with_spec(d, {U("10:05"): ins}, config.symbol("EURUSD"),
                        cost=CostModel(trade_through_pips=0.5))
    assert one(res)["exit_reason"] == ("target" if reached else "end_of_data")


@pytest.mark.parametrize("reached", [True, False])
def test_xauusd_limit_uses_literal_fractional_pip_threshold_with_spread(reached):
    # Raw threshold is 2000.0756; the former digits rounding to 3 places
    # widened it to 2000.076 and incorrectly admitted the off-tick quote.
    spec = config.symbol("XAUUSD")
    ask_low = 2000.075 if reached else 2000.076
    bid_low = ask_low - 0.01
    d = m1({5: (2001.0,) * 4, 6: (2001.0, 2001.0, bid_low, 2001.0)},
           base=2001.0, spread=0.01)
    ins = PlaceOrder("limit", "long", 2000.0806, 1990.0)
    res = run_backtest(d, Script({U("10:05"): ins}), symbol="XAUUSD", spec=spec,
                       timeframe="M5", segments=SYNTH_SEGMENTS,
                       cost=CostModel(trade_through_pips=0.5),
                       sizing=Sizing("fixed", lots=0.1))
    assert bool(res.trades) is reached


@pytest.mark.parametrize("reached", [True, False])
def test_xauusd_limit_exact_half_pip_threshold_and_one_tick_off(reached):
    # 2000.080 - 0.5 pip (0.005) = ask 2000.075; the next XAU tick is 0.001.
    spec = config.symbol("XAUUSD")
    ask_low = 2000.075 if reached else 2000.076
    bid_low = ask_low - 0.01
    d = m1({5: (2001.0,) * 4, 6: (2001.0, 2001.0, bid_low, 2001.0)},
           base=2001.0, spread=0.01)
    ins = PlaceOrder("limit", "long", 2000.080, 1990.0)
    res = run_backtest(d, Script({U("10:05"): ins}), symbol="XAUUSD", spec=spec,
                       timeframe="M5", segments=SYNTH_SEGMENTS,
                       cost=CostModel(trade_through_pips=0.5),
                       sizing=Sizing("fixed", lots=0.1))
    assert bool(res.trades) is reached


def test_shadow_config_legacy_cost_shape_and_forward_execution_restores_new_options(tmp_path):
    from test_shadow import frozen_strategy
    strategy = frozen_strategy(tmp_path)
    symbols = {"EURUSD": config.symbol("EURUSD")}
    common = dict(symbols=symbols, sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                  warmup_days=0, simulated=True, now="2024-07-10T10:00:00Z")
    root = tmp_path / "shadow"
    legacy = register(root, "legacy", strategy, "sim", cost=CostModel(), **common)
    legacy_settings = legacy.info()[0]
    assert legacy_settings["cost"] == {"mode": "data", "spread_pips": None, "slippage_pips": 0.0}
    old_forward = ForwardExecution(legacy_settings, Script({})).cost
    assert old_forward.commission_usd_per_lot == old_forward.trade_through_pips == 0
    for name, model, present, absent in (
            ("commission", CostModel(commission_usd_per_lot=7), "commission_usd_per_lot", "trade_through_pips"),
            ("through", CostModel(trade_through_pips=2), "trade_through_pips", "commission_usd_per_lot"),
            ("both", CostModel(commission_usd_per_lot=7, trade_through_pips=2), None, None)):
        journal = register(root, name, strategy, "sim", cost=model, **common)
        saved = journal.info()[0]
        restored = ForwardExecution(saved, Script({})).cost
        if name == "both":
            assert saved["cost"]["commission_usd_per_lot"] == 7
            assert saved["cost"]["trade_through_pips"] == 2
            assert restored.commission_usd_per_lot == 7 and restored.trade_through_pips == 2
        else:
            assert saved["cost"][present] == (7 if present == "commission_usd_per_lot" else 2)
            assert absent not in saved["cost"]
            assert getattr(restored, present) == (7 if present == "commission_usd_per_lot" else 2)
            assert getattr(restored, absent) == 0


def test_backtest_parser_exposes_cost_options(monkeypatch):
    seen = {}
    monkeypatch.setattr(backtest_cli, "cmd_backtest", lambda args: seen.update(vars(args)))
    backtest_cli.main(["backtest", "--commission", "6", "--trade-through", "2"])
    assert seen["commission"] == 6
    assert seen["trade_through"] == 2
