import json

import pytest

from conftest import SPEC, SYNTH_SEGMENTS
from test_bt_fills import Script, U, m1
from fx.backtest import Close, CostModel, Open, PlaceOrder, Sizing, run_backtest
from fx.backtest.disk_market import run_disk_backtest
from fx.backtest.ledger import write_run
from fx.backtest.simulation import first_balance_depletion
from fx.backtest.truncation import check_truncation
from fx.data import store


def settings(balance, commission=0.0):
    return dict(symbol="EURUSD", spec=SPEC, timeframe="M5", start=U("10:00"), end=U("10:30"),
                segments=SYNTH_SEGMENTS, cost=CostModel(commission_usd_per_lot=commission),
                sizing=Sizing("fixed", lots=1), initial_balance=balance)


@pytest.mark.parametrize("fraction,initial,expected_balance", [(1.0, 20, 0), (0.5, 9, -11)])
def test_full_and_partial_settlement_halt_before_new_orders(tmp_path, fraction, initial, expected_balance):
    market = m1(n=30, base=100, spread=0)
    options = settings(initial, commission=20)
    plan = {U("10:05"): Open("long", stop=90), U("10:10"): Close(fraction=fraction),
            U("10:15"): PlaceOrder("stop", "long", price=100, stop=90),
            U("10:20"): Open("short", stop=110)}
    strategy = Script(plan)
    result = run_backtest(market, strategy, **options)
    assert result.n_decisions == len(strategy.seen) == 2
    assert result.balance == expected_balance and len(result.trades) == 1
    trade, = result.trades
    event = {"balance": 0 if fraction == 1 else -1, "partial_exit": fraction != 1,
             "time": U("10:10").isoformat(), "trade_id": 1}
    assert trade["balance_depletion"] == event == first_balance_depletion(result.trades)
    assert trade["pnl_usd"] == -20 and trade["commission_usd"] == 20
    assert not result.orders and not result.final_state["position"] and not result.final_state["pending"]
    if fraction != 1:
        partial, = trade["partial_exits"]
        assert partial["balance_after"] == -1 and partial["commission_usd"] == 10
        assert trade["exit_time"] == partial["time"] and trade["exit_price"] == partial["price"]
        assert trade["exit_reason"] == "balance_depleted" and trade["exit_lots"] == 0.5
    else:
        assert trade["exit_reason"] == "signal_close"
    write_run(tmp_path / "run", result)
    summary = json.loads((tmp_path / "run/summary.json").read_bytes())
    assert summary["balance_depletion"] == event and summary["final_balance"] == result.balance

    data, work = tmp_path / "data", tmp_path / "work"
    store.merge_write(data, "EURUSD", market)
    work.mkdir()
    disk, _ = run_disk_backtest(work, data, Script(plan), warm=U("10:00"), **options)
    assert disk == result
    cuts = [U("10:10"), U("10:11"), U("10:22")]
    full = run_backtest(market, Script(plan), snapshots=cuts, **options)
    assert full.snapshots[cuts[0]]["position"] and full.snapshots[cuts[0]]["pending"]
    assert [full.snapshots[t] for t in cuts[1:]] == [result.final_state] * 2
    check_truncation(lambda: Script(plan), market, cuts, full_result=full,
                     **{k: v for k, v in options.items() if k != "end"})


def test_triggered_order_can_stop_out_on_the_same_bar_and_never_reenter():
    market = m1({6: (100, 104, 100, 103)}, n=30, base=100, spread=0)
    strategy = Script({U("10:05"): PlaceOrder("stop", "long", price=102, stop=101),
                       U("10:10"): Open("long", stop=95), U("10:15"): PlaceOrder("limit", "long", 100, 95)})
    result = run_backtest(market, strategy, **settings(50))
    trade, = result.trades
    order, = result.orders
    assert order["status"] == "filled" and not trade["entry_order"]["filled_at_open"]
    assert trade["exit_time"] == trade["entry_time"] == U("10:06")
    assert trade["balance_depletion"]["time"] == U("10:06").isoformat()
    assert result.balance < 0 and strategy.seen == [U("10:05")]


def test_end_of_data_depletion_keeps_state_before_the_forced_close():
    options = settings(20, commission=20)
    result = run_backtest(m1(n=30, base=100, spread=0), Script({U("10:05"): Open("long", stop=90)}), **options)
    trade, = result.trades
    assert trade["exit_reason"] == "end_of_data" and trade["balance_depletion"]["time"] == options["end"].isoformat()
    assert trade["balance_depletion"]["balance"] == result.balance == 0
    assert result.final_state["position"] and result.final_state["balance"] == 20
    assert "balance_depletion" not in result.final_state


def test_floating_loss_and_positive_settled_balance_do_not_halt():
    market = m1({i: (99,) * 4 for i in range(6, 11)}, n=30, base=100, spread=0)
    strategy = Script({U("10:05"): Open("long", stop=90), U("10:15"): Close(),
                       U("10:20"): Open("long", stop=90)})
    result = run_backtest(market, strategy, **settings(1))
    assert result.balance == 1 and len(result.trades) == 2
    assert result.n_decisions == 6 and first_balance_depletion(result.trades) is None
