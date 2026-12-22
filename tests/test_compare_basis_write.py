import json
from types import SimpleNamespace

import pandas as pd
import pytest

from fx import cli
from fx.data import config
from fx.backtest.ledger import M1Fingerprint, fingerprint_m1_parquet, write_run
from conftest import random_walk_m1


def _m1(rows):
    return pd.DataFrame({
        "time": pd.date_range("2024-01-01", periods=rows, freq="min", tz="UTC"),
        **{f"{side}_{field}": [1.0 + i / 100 for i in range(rows)]
           for side in ("bid", "ask") for field in ("open", "high", "low", "close")},
        "volume": [1.0] * rows,
        "source": ["synthetic"] * rows,
    })


def test_raw_m1_fingerprint_is_chunk_independent():
    frame = _m1(4)
    whole = M1Fingerprint()
    whole.update(frame)
    chunked = M1Fingerprint()
    chunked.update(frame.iloc[:1])
    chunked.update(frame.iloc[1:3])
    chunked.update(frame.iloc[3:])
    assert whole.result() == chunked.result()
    assert whole.result()["rows"] == 4


def test_parquet_fingerprint_matches_in_memory_rows(tmp_path):
    frame = _m1(4)
    target = tmp_path / "m1" / "EURUSD"
    target.mkdir(parents=True)
    frame.to_parquet(target / "2024.parquet", index=False)
    expected = M1Fingerprint()
    expected.update(frame)
    actual = fingerprint_m1_parquet(tmp_path, "EURUSD", frame.time.iloc[0],
                                    frame.time.iloc[-1] + pd.Timedelta(minutes=1), batch_size=2)
    assert actual == expected.result()


def test_write_run_persists_explicit_disabled_spread_floor(tmp_path):
    result = SimpleNamespace(
        trades=[], rejects=[], n_decisions=0, orders=[],
        params={"initial_balance": 1000.0, "cost_model": "data"},
    )
    run = tmp_path / "run"
    write_run(run, result, {"spread_floor_enabled": False})
    params = json.loads((run / "params.json").read_text(encoding="utf-8"))
    assert params["spread_floor_enabled"] is False
    assert params["spread_floor_pips"] is None


@pytest.mark.parametrize("disk", [False, True])
def test_cli_run_writes_comparison_evidence(tmp_path, monkeypatch, disk):
    data = tmp_path / "data"
    symbol_dir = data / "m1" / "EURUSD"
    symbol_dir.mkdir(parents=True)
    frame = random_walk_m1(start="2019-03-04", days=10, seed=3)
    frame.to_parquet(symbol_dir / "2019.parquet", index=False)
    runs = tmp_path / "runs"
    monkeypatch.setattr(config, "data_dir", lambda: data)
    real_path = config.path
    monkeypatch.setattr(config, "path", lambda key: runs if key == "runs_dir" else real_path(key))
    args = SimpleNamespace(
        strategy="ma_cross", symbol="EURUSD", tf="M15", segment=None,
        start="2019-03-06", end="2019-03-10", holdout=False,
        tag="disk" if disk else "memory", param=None, cost="data", spread=None,
        spread_floor=None, use_spread_floor=False, slippage=0.0, commission=0.0,
        trade_through=0.0, lots=None, risk=None, balance=None, warmup_days=1,
        disk_market=tmp_path / "market" if disk else None,
    )
    if disk:
        args.disk_market.mkdir()
    cli.cmd_backtest(args)
    (run_dir,) = list(runs.iterdir())
    params = json.loads((run_dir / "params.json").read_text(encoding="utf-8"))
    assert params["segment"] is None
    assert params["data_fingerprint"]["rows"] == params["m1_rows"]
    assert params["data_fingerprint"]["sha256"]
    assert params["deps_sha256"] and len(params["deps_sha256"]) == 64
    assert params["strategy_freeze"]["code_sha256"]
    assert params["entrypoint"] == "cli"
    assert params["balance_policy"] == "stop_on_nonpositive_settled_balance_v1"
    assert params["pnl_units"] == ["USD", "pips"]
    assert params["spread_floor_enabled"] is False and params["spread_floor_pips"] is None
    assert params["quote_digits"] == config.symbol("EURUSD")["digits"]
    assert params["commission_usd_per_lot"] == 0.0
    assert params["trade_through_pips"] == 0.0
    from fx.backtest.compare_basis import derive_comparison_basis
    assert derive_comparison_basis(params)["missing"] == []


@pytest.mark.parametrize("option,value,message", [
    ("--balance", "0", "初始資金必須為正"),
    ("--balance", "nan", "初始資金必須為正"),
    ("--warmup-days", "-1", "暖機天數不能為負"),
])
def test_cli_rejects_invalid_account_and_preload_before_loading_data(option, value, message, monkeypatch):
    from fx.data import store
    monkeypatch.setattr(store, "read_m1", lambda *a, **kw: pytest.fail("不應讀取行情"))
    with pytest.raises(SystemExit, match=message):
        cli.main(["backtest", "--start", "2019-03-06", "--end", "2019-03-10", option, value])


def test_fingerprint_without_optional_source_column():
    frame = _m1(4).drop(columns=["source"])
    a = M1Fingerprint(); a.update(frame)
    b = M1Fingerprint(); b.update(frame.iloc[:2]); b.update(frame.iloc[2:])
    assert a.result() == b.result() and a.result()["rows"] == 4
    empty = _m1(4); empty["source"] = ""
    c = M1Fingerprint(); c.update(empty)
    assert c.result()["sha256"] != a.result()["sha256"]
