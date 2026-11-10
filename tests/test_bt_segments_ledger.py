"""保留段守衛、命令行拒絕、摘要統計。"""
import json

import pandas as pd
import pytest

from fx import cli
from fx.backtest.ledger import summarize
from fx.backtest.segments import HoldoutError, guard, overlaps_holdout
from fx.data import config

SEG = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
       "holdout": ["2024-01-01", None]}


def test_config_segments():
    assert config.settings()["segments"] == SEG


@pytest.mark.parametrize("start,end,hit", [
    ("2015-01-01", "2021-01-01", False),
    ("2021-01-01", "2024-01-01", False),            # 右開：不碰保留段
    ("2023-06-01", "2024-01-01 00:01", True),
    ("2024-03-01", "2024-04-01", True),
    ("2030-01-01", "2031-01-01", True),
])
def test_overlaps_holdout(start, end, hit):
    assert overlaps_holdout(SEG, start, end) is hit


def test_guard_refuses_without_flag_and_logs_with_flag(tmp_path):
    log = tmp_path / "h.log"
    with pytest.raises(HoldoutError):
        guard(SEG, "2023-12-01", "2024-02-01", allow=False, log_path=log, strategy="s",
              symbol="EURUSD", timeframe="M15")
    assert not log.exists()
    assert guard(SEG, "2015-01-01", "2016-01-01", allow=False, log_path=log, strategy="s",
                 symbol="EURUSD", timeframe="M15") is False
    assert guard(SEG, "2023-12-01", "2024-02-01", allow=True, log_path=log, strategy="s",
                 symbol="EURUSD", timeframe="M15") is True
    line = log.read_text(encoding="utf-8").splitlines()
    assert len(line) == 1 and "\ts\tEURUSD\tM15\t2023-12-01 00:00:00+00:00\t2024-02-01 00:00:00+00:00" in line[0]


def test_cli_refuses_holdout_before_reading_data(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("不應讀數據")
    monkeypatch.setattr("fx.data.store.read_m1", boom)
    real = config.path
    log = tmp_path / "h.log"                       # 不碰入庫的真日誌
    monkeypatch.setattr(config, "path", lambda k: log if k == "holdout_log" else real(k))
    for argv in (["backtest", "--start", "2023-12-01", "--end", "2024-02-01"],
                 ["backtest", "--segment", "holdout", "--end", "2025-01-01"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert "保留段" in str(e.value)
    assert not log.exists()


def _t(pnl, reason="stop"):
    return {"pnl_usd": pnl, "pnl_pips": pnl / 10, "exit_reason": reason, "spread_cost_usd": 1.0,
            "slippage_usd": 0.5, "cost_usd": 1.5, "entry_time": pd.Timestamp("2020-01-01", tz="UTC"),
            "exit_time": pd.Timestamp("2020-01-02", tz="UTC")}


def test_summary_numbers():
    s = summarize([_t(100, "target"), _t(-50), _t(-50), _t(200, "target"), _t(-100, "signal_close")], 1000)
    assert s["n_trades"] == 5 and s["win_rate"] == pytest.approx(0.4)
    assert s["payoff_ratio"] == pytest.approx(150 / (200 / 3))
    assert s["expectancy_usd"] == pytest.approx(20)
    assert s["max_drawdown_usd"] == pytest.approx(100)          # 1100 → 1000
    assert s["max_drawdown_pct"] == pytest.approx(100 / 1100 * 100)
    assert s["by_exit_reason"]["target"] == {"n": 2, "pnl_usd": 300, "pnl_pips": 30}
    assert s["cost_usd"] == {"spread": 5.0, "slippage": 2.5, "total": 7.5}
    json.dumps(s, default=str)


def test_summary_empty():
    assert summarize([], 1000) == {"n_trades": 0, "initial_balance": 1000}
