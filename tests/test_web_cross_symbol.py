"""策略詳情頁「跑一次回測」換品種：研究用跨品種試跑。

全部在臨時目錄：臨時策略庫（凍結的 EURUSD 測試策略）、合成 EURUSD／XAUUSD M1、臨時 runs/。
不讀寫倉庫真的 strategies/、data/、runs/，不寫真 holdout_usage.log。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pandas as pd
import pytest

from fx.data import config, store
from fx.strategies import BUILTIN
from fx.strategies.loader import discover
from fx.web import api, jobs
from fx.web.api import ApiError, App

from screen_util import EDGE, freeze_now, make_data, make_strategy

SEGMENTS = config.settings()["segments"]          # 子進程照真設定判段：測試區間取在真調參段內
CODE = "edge_cross"


def _tree(d: Path) -> dict:
    return {str(p.relative_to(d)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(d.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("cross")
    sdir, data_dir, runs = root / "strategies", root / "data", root / "runs"
    sdir.mkdir()
    runs.mkdir()
    d = make_strategy(sdir, CODE)                               # 規則單宣告 EURUSD，已凍結
    # 點值按品種從系統取（寫死點值的策略不准換品種試跑，見 test_trial_symbol_guards）
    src = (d / "strategy.py").read_text(encoding="utf-8")
    src = src.replace("from fx.backtest.strategy import Close, Open",
                      "from fx.backtest.strategy import Close, Open\nfrom fx.backtest.symbol_info import point_size")
    src = src.replace('self.params["stop_pips"] * 0.0001', 'self.params["stop_pips"] * point_size(ctx.symbol)')
    (d / "strategy.py").write_text(src, encoding="utf-8")
    freeze_now(d)
    eur = make_data(data_dir, EDGE, start="2016-01-04", end="2016-02-20")
    xau = eur.copy()
    for col in [c for c in xau.columns if c.startswith(("bid_", "ask_"))]:
        xau[col] = xau[col] * 1000                              # 1100 附近，像黃金的價位
    out = store.m1_dir(data_dir, "XAUUSD")
    out.mkdir(parents=True, exist_ok=True)
    for y, g in xau.groupby(xau["time"].dt.year):
        g.reset_index(drop=True).to_parquet(out / f"{y}.parquet")
    registry, errors = discover(sdir, reserved=set(BUILTIN))
    assert CODE in registry, errors
    app = App(runs_dir=runs, data_dir=data_dir, segments=SEGMENTS, symbols=config.symbols(),
              registry={**BUILTIN, **registry}, strategies_dir=sdir)
    return {"root": root, "sdir": sdir, "runs": runs, "app": app}


def _form(**kw):
    f = {"strategy": CODE, "symbol": "XAUUSD", "tf": "H1", "start": "2016-01-11", "end": "2016-02-13",
         "cost": "data", "slippage": 0, "sizing": "risk", "risk": 1, "balance": 10000, "params": {}}
    f.update(kw)
    return f


def _wait(mgr, jid, timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = mgr.get(jid)
        if j["status"] in ("done", "failed"):
            return j
        time.sleep(0.1)
    raise AssertionError(f"任務 {jid} 超時：{mgr.get(jid)}")


def test_frozen_strategy_runs_on_other_symbol_with_that_symbols_spec(env):
    app = env["app"]
    holdout_log = config.ROOT / "holdout_usage.log"
    validation_log = config.path("validation_log")
    logs_before = {p: (p.read_bytes() if p.exists() else None) for p in (holdout_log, validation_log)}
    tree_before = _tree(env["sdir"])
    mgr = jobs.JobManager(app, env={"FX_STRATEGIES_DIR": str(env["sdir"])})
    try:
        cross = _wait(mgr, mgr.submit(_form())["id"])
        same = _wait(mgr, mgr.submit(_form(symbol="EURUSD"))["id"])
    finally:
        mgr.shutdown()
    assert cross["status"] == "done", cross["message"]
    assert same["status"] == "done", same["message"]

    _, d = api.run_detail(app, cross["run_id"])
    p = d["params"]
    assert p["symbol"] == "XAUUSD" and "_XAUUSD_" in cross["run_id"]
    assert p["quote_digits"] == config.symbol("XAUUSD")["digits"] == 3       # 用 XAUUSD 的規格
    assert p["cross_symbol"] is True and p["declared_symbol"] == "EURUSD"
    assert p["strategy_freeze"]["status"] == "frozen" and p["holdout"] is False
    trades = d.get("trades") or json.loads((app.run_dir(cross["run_id"]) / "trades.json").read_text())
    trades = trades if isinstance(trades, list) else trades.get("trades", [])
    assert trades, "合成數據上應有成交"
    pip = config.symbol("XAUUSD")["pip_size"]
    t = trades[0]
    sign = 1 if t["direction"] == "long" else -1
    assert t["symbol"] == "XAUUSD"
    assert t["pnl_pips"] == pytest.approx(sign * (t["exit_price"] - t["entry_price"]) / pip, rel=1e-6, abs=1e-6)

    rows = {r["run_id"]: r for r in api.list_runs(app)[1]["runs"]}
    assert rows[cross["run_id"]]["cross_symbol"] is True
    assert rows[cross["run_id"]]["declared_symbol"] == "EURUSD"
    assert rows[same["run_id"]]["cross_symbol"] is False
    _, ds = api.run_detail(app, same["run_id"])
    assert "cross_symbol" not in ds["params"] and "declared_symbol" not in ds["params"]

    # 不寫篩選記錄、不動凍結／規則單／流程狀態；不碰保留段與驗證段日誌
    assert _tree(env["sdir"]) == tree_before
    assert not any(env["sdir"].rglob("篩選記錄.json"))
    assert {p: (p.read_bytes() if p.exists() else None) for p in logs_before} == logs_before


@pytest.mark.parametrize("kw", [{"end": "2024-02-01"}, {"start": "2024-01-02", "end": "2024-02-01"},
                                {"start": "2023-06-01", "end": "2024-01-02"}])
def test_cross_symbol_request_cannot_touch_holdout(env, tmp_path, kw):
    calls = []
    mgr = jobs.JobManager(env["app"], runner=lambda *a, **k: calls.append(a) or (1, "", ""))
    try:
        with pytest.raises(ApiError) as e:
            mgr.submit(_form(**kw))
        assert e.value.status == 400 and "保留段" in e.value.message
    finally:
        mgr.shutdown()
    assert calls == [] and mgr.list() == []


def test_cross_symbol_argv_never_has_holdout_and_uses_requested_symbol(env):
    req = jobs.validate(env["app"], _form())
    argv = jobs.build_argv(req, "t", python="/py")
    assert argv[argv.index("--symbol") + 1] == "XAUUSD" and "--holdout" not in argv


def test_unknown_symbol_still_refused(env):
    with pytest.raises(ApiError):
        jobs.validate(env["app"], _form(symbol="GBPUSD"))


def test_cli_cross_symbol_over_holdout_still_refused_without_flag(env, monkeypatch):
    from fx import cli
    monkeypatch.setenv("FX_RUNS_DIR", str(env["runs"]))
    with pytest.raises(SystemExit) as e:
        cli.main(["backtest", "--strategy", "ma_cross", "--symbol", "XAUUSD", "--tf", "H1",
                  "--start", "2023-12-01", "--end", "2024-02-01"])
    assert "保留段" in str(e.value)
