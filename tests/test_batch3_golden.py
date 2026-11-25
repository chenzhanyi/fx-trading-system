"""Byte-stable execution regression against the c95afb4 baseline."""
import json
from pathlib import Path

from fx import backtest
from fx.backtest.ledger import _jsonable
from fx.stratgen.verify import _jsonable_trades
from data import gen_batch3_golden as cases

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests/data/batch3_golden.json").read_text(encoding="utf-8"))


def test_default_costs_match_baseline_golden():
    # The shared scenario factory uses a fixed seed, synthetic M1 only, and omits
    # cost= so the production defaults remain under test.
    scenarios = cases.scenarios(backtest)
    assert GOLDEN["source_commit"] == cases.BASELINE
    assert set(scenarios) == set(GOLDEN["scenarios"])
    for name, result in scenarios.items():
        expected = GOLDEN["scenarios"][name]
        assert _jsonable_trades(result) == expected["content"], name
        # Same encoding used by ledger.write_run; preserves key order and exact bytes.
        assert json.dumps(_jsonable(result.params), ensure_ascii=False, indent=1) == expected["params"], name

    assert [x["exit_reason"] for x in scenarios["target"].trades] == ["target"]
    assert [x["exit_reason"] for x in scenarios["stop"].trades] == ["stop"]
    assert [x["exit_reason"] for x in scenarios["both_stop"].trades] == ["both_stop"]
    for name in ("limit_intrabar", "limit_open", "limit_open_stop", "stop_order"):
        assert scenarios[name].orders and scenarios[name].orders[0]["status"] == "filled"
    assert scenarios["limit_intrabar"].trades[0]["entry_order"]["filled_at_open"] is False
    assert scenarios["limit_open"].trades[0]["entry_order"]["filled_at_open"] is True
    assert scenarios["limit_open_stop"].trades[0]["entry_order"]["filled_at_open"] is True
    assert scenarios["limit_open_stop"].trades[0]["exit_reason"] == "stop"
    assert scenarios["stop_order"].orders[0]["kind"] == "stop"
    assert scenarios["partial_eod"].trades[0]["exit_reason"] == "end_of_data"
    assert scenarios["partial_eod"].trades[0]["partial_exits"]
    assert scenarios["rejected_order"].orders[0]["status"] == "rejected"
    assert scenarios["rejected_order"].rejects
    assert [x["exit_reason"] for x in scenarios["short_target"].trades] == ["target"]
    assert scenarios["short_limit"].orders[0]["status"] == "filled"
    assert scenarios["short_limit"].trades[0]["direction"] == "short"
