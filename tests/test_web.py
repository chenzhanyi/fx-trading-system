"""分析平台後端：列表、詳情、K 線窗口、路徑校驗、保留段、重跑任務。

全部用臨時目錄裡的合成數據與合成回測，不讀真實 data/ 與 runs/，不寫真實 holdout_usage.log。
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from pathlib import Path

import pandas as pd
import pytest

from conftest import random_walk_m1
from fx.backtest import CostModel, HoldoutPass, Sizing, run_backtest
from fx.backtest.ledger import write_run
from fx.data import config, derived, store
from fx.strategies import REGISTRY
from fx.strategies.ma_cross import MACross
from fx.web import api, jobs
from fx.web.api import ApiError, App
from fx.web.server import make_server

SEGMENTS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
            "holdout": ["2024-01-01", None]}
CUT = int(pd.Timestamp("2024-01-01", tz="UTC").timestamp())
RUN_A = "20231201-000000_ma_cross_EURUSD_M15"
RUN_H = "20240201-000000_ma_cross_EURUSD_M15"


def _sec(s):
    return int(pd.Timestamp(s, tz="UTC").timestamp())


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("web")
    data_dir, runs_dir = root / "data", root / "runs"
    m1 = random_walk_m1(start="2023-12-11", days=28, seed=3)
    store.merge_write(data_dir, "EURUSD", m1)
    derived.build(data_dir, "EURUSD", log=lambda *a: None)
    spec = config.symbol("EURUSD")
    m1n = store.read_m1(data_dir, "EURUSD")
    for run_id, start, end, holdout in ((RUN_A, "2023-12-18", "2024-01-01", False),
                                        (RUN_H, "2024-01-02", "2024-01-06", True)):
        res = run_backtest(m1n[m1n["time"] < pd.Timestamp(end, tz="UTC")], MACross(fast=3, slow=8),
                           symbol="EURUSD", spec=spec, timeframe="M15", start=start, end=end,
                           cost=CostModel("data"), sizing=Sizing("fixed", lots=0.1), segments=SEGMENTS,
                           holdout=HoldoutPass("ma_cross", log_path=root / "holdout.log") if holdout else None)
        write_run(runs_dir / run_id, res, {"run_id": run_id, "segment": None, "holdout": holdout})
    (runs_dir / "not-a-run").mkdir()                       # 沒有 params.json：不列出
    app = App(runs_dir=runs_dir, data_dir=data_dir, segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)
    return {"root": root, "data": data_dir, "runs": runs_dir, "app": app}


# ── 列表與詳情 ──────────────────────────────────────────
def test_list_runs(env):
    st, out = api.list_runs(env["app"])
    assert st == 200
    rows = {r["run_id"]: r for r in out["runs"]}
    assert set(rows) == {RUN_A, RUN_H}
    a, h = rows[RUN_A], rows[RUN_H]
    assert a["strategy_key"] == "ma_cross" and a["strategy_title"] == "均線交叉"
    assert a["segment"]["label"] == "驗證" and a["holdout"] is False
    assert h["holdout"] is True and h["segment"]["label"] == "保留"
    assert a["n_trades"] > 0 and 0 <= a["win_rate"] <= 1
    assert a["strategy_params"]["fast"] == 3 and a["ran_at"].startswith("2023-12-01")
    json.dumps(out, allow_nan=False)


def test_run_detail_groups_and_overlays(env):
    st, d = api.run_detail(env["app"], RUN_A)
    assert st == 200
    n = d["summary"]["n_trades"]
    for g in ("by_exit_reason", "by_direction", "by_year"):
        assert sum(r["n"] for r in d["groups"][g].values()) == n
    tot = sum(r["pnl_usd"] for r in d["groups"]["by_direction"].values())
    assert tot == pytest.approx(d["summary"]["net_pnl_usd"])
    ov = d["strategy"]["overlays"]
    assert [(o["kind"], o["period"]) for o in ov] == [("sma", 3), ("sma", 8)]
    assert d["rerun_allowed"] is True
    _, t = api.run_trades(env["app"], RUN_A)
    assert len(t["trades"]) == n
    _, r = api.run_rejects(env["app"], RUN_A)
    assert isinstance(r["rejects"], list)


def test_run_orders_and_partials(env, tmp_path):
    """用了掛單、分批平倉的回測：orders.json 經接口給出；沒有掛單的回測給空列表；分組統計仍按一筆一行。"""
    from fx.backtest import Close, PlaceOrder

    _, o = api.run_orders(env["app"], RUN_A)
    assert o == {"orders": []}

    class S:
        def on_bar(self, ctx):
            p = ctx.position
            if p is not None:
                return Close(fraction=0.5) if not p.partial_exits else (Close() if p.unrealized_pips < -3 else None)
            if ctx.order is not None:
                return None
            b = ctx.bars("M15", 4)
            return PlaceOrder("stop", "long", float(b["ask_high"].max()), float(b["bid_low"].min()), expire_bars=2)

    runs = tmp_path / "runs"
    m1n = store.read_m1(env["data"], "EURUSD")
    res = run_backtest(m1n[m1n["time"] < pd.Timestamp("2024-01-01", tz="UTC")], S(), symbol="EURUSD",
                       spec=config.symbol("EURUSD"), timeframe="M15", start="2023-12-18", end="2024-01-01",
                       sizing=Sizing("fixed", lots=0.1), segments=SEGMENTS)
    rid = "20231202-000000_orders_EURUSD_M15"
    summary = write_run(runs / rid, res, {"run_id": rid})
    assert res.orders and any(t.get("partial_exits") for t in res.trades)
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(), registry=REGISTRY)
    st, out = api.run_orders(app, rid)
    assert st == 200 and len(out["orders"]) == len(res.orders) == summary["n_orders"]
    assert {x["status"] for x in out["orders"]} >= {"filled"}
    _, d = api.run_detail(app, rid)
    assert sum(r["n"] for r in d["groups"]["by_direction"].values()) == len(res.trades)
    assert sum(r["pnl_usd"] for r in d["groups"]["by_direction"].values()) == pytest.approx(d["summary"]["net_pnl_usd"])
    assert d["summary"]["final_balance"] == pytest.approx(res.balance)
    json.dumps(out, allow_nan=False)


def test_overlays_are_optional(env):
    class Bare:
        def __init__(self, **p):
            self.params = {"k": 1, **p}

        def on_bar(self, ctx):
            return None

    app = App(runs_dir=env["runs"], data_dir=env["data"], segments=SEGMENTS,
              symbols=config.symbols(), registry={"bare": Bare})
    info = app.strategy_info("bare", {})
    assert info["overlays"] == [] and info["title"] == "bare" and info["param_labels"] == {}


# ── 路徑校驗 ────────────────────────────────────────────
@pytest.mark.parametrize("bad", ["../runs", "..", "a/../../etc", "/etc/passwd", "x\\y", "", "a b",
                                 "../../data/m1/EURUSD"])
def test_run_id_traversal_rejected(env, bad):
    with pytest.raises(ApiError) as e:
        env["app"].run_dir(bad)
    assert e.value.status in (400, 404)


def test_symlink_out_of_runs_rejected(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "params.json").write_text("{}")
    link = env["runs"] / "evil_link"
    link.symlink_to(outside)
    try:
        with pytest.raises(ApiError) as e:
            env["app"].run_dir("evil_link")
        assert e.value.status == 404
    finally:
        link.unlink()


@pytest.mark.parametrize("q", [{"symbol": "../m1", "tf": "M15"}, {"symbol": "EURUSD", "tf": "../x"},
                               {"symbol": "GBPJPY", "tf": "M15"}, {"symbol": "EURUSD", "tf": "M2"}])
def test_bars_bad_symbol_or_tf(env, q):
    with pytest.raises(ApiError) as e:
        api.bars(env["app"], {**q, "from": _sec("2023-12-18"), "to": _sec("2023-12-19")})
    assert e.value.status == 400


# ── K 線窗口 ────────────────────────────────────────────
def test_bars_window_is_left_closed_right_open(env):
    a, b = _sec("2023-12-19 10:00"), _sec("2023-12-19 12:00")
    _, out = api.bars(env["app"], {"symbol": "EURUSD", "tf": "M15", "from": a, "to": b})
    assert out["t"][0] >= a and out["t"][-1] < b and out["t"][-1] == b - 900
    assert all(ct - t == 900 for t, ct in zip(out["t"], out["ct"]))
    assert out["t"] == sorted(out["t"]) and out["n"] == len(out["bc"]) == len(out["ac"])
    assert all(ac >= bc for ac, bc in zip(out["ac"], out["bc"]))
    assert out["data_start"] == _sec("2023-12-11")


def test_bars_values_match_resample(env):
    m1 = store.read_m1(env["data"], "EURUSD")
    from fx.data.resample import resample
    h1 = resample(m1, "H1")
    a, b = _sec("2023-12-20"), _sec("2023-12-21")
    _, out = api.bars(env["app"], {"symbol": "EURUSD", "tf": "H1", "from": a, "to": b})
    ref = h1[(h1["open_time"] >= pd.Timestamp(a, unit="s", tz="UTC"))
             & (h1["open_time"] < pd.Timestamp(b, unit="s", tz="UTC"))]
    assert out["n"] == len(ref)
    assert out["bh"] == pytest.approx(ref["bid_high"].round(6).tolist())


@pytest.mark.parametrize("tf,step", [("M1", 60), ("M5", 300), ("H1", 3600)])
def test_bars_each_timeframe(env, tf, step):
    a = _sec("2023-12-19 10:00")
    _, out = api.bars(env["app"], {"symbol": "EURUSD", "tf": tf, "from": a, "to": a + 40 * step})
    assert out["n"] > 0 and out["tf_seconds"] == step
    assert all(t % step == 0 for t in out["t"])


def test_bars_h4_d1_follow_new_york_open(env):
    a, b = _sec("2023-12-18"), _sec("2023-12-23")
    _, d1 = api.bars(env["app"], {"symbol": "EURUSD", "tf": "D1", "from": a, "to": b})
    # 冬令時紐約 17:00 = UTC 22:00
    assert d1["n"] >= 4 and all(pd.Timestamp(t, unit="s").hour == 22 for t in d1["t"])
    _, h4 = api.bars(env["app"], {"symbol": "EURUSD", "tf": "H4", "from": a, "to": b})
    assert {pd.Timestamp(t, unit="s").hour for t in h4["t"]} <= {22, 2, 6, 10, 14, 18}


def test_bars_limit_keep(env):
    a, b = _sec("2023-12-18"), _sec("2023-12-22")
    q = {"symbol": "EURUSD", "tf": "M15", "from": a, "to": b, "limit": 10}
    _, full = api.bars(env["app"], {**q, "limit": 20000})
    _, end = api.bars(env["app"], {**q, "keep": "end"})
    _, start = api.bars(env["app"], {**q, "keep": "start"})
    assert end["truncated"] and end["t"] == full["t"][-10:] and start["t"] == full["t"][:10]


def test_bars_bad_window(env):
    with pytest.raises(ApiError):
        api.bars(env["app"], {"symbol": "EURUSD", "tf": "M15", "from": 10, "to": 10})
    with pytest.raises(ApiError):
        api.bars(env["app"], {"symbol": "EURUSD", "tf": "M15", "from": "x", "to": 10})


# ── 保留段 ──────────────────────────────────────────────
def test_bars_holdout_refused(env):
    with pytest.raises(ApiError) as e:
        api.bars(env["app"], {"symbol": "EURUSD", "tf": "M15", "from": CUT, "to": CUT + 86400})
    assert e.value.status == 403
    with pytest.raises(ApiError) as e:         # 帶一個非保留段的回測也不行
        api.bars(env["app"], {"symbol": "EURUSD", "tf": "M15", "from": CUT, "to": CUT + 86400,
                              "run": RUN_A})
    assert e.value.status == 403


@pytest.mark.parametrize("tf", ["M1", "M15", "H4", "D1"])
def test_bars_straddling_cutoff_is_clipped(env, tf):
    _, out = api.bars(env["app"], {"symbol": "EURUSD", "tf": tf, "from": CUT - 5 * 86400,
                                   "to": CUT + 5 * 86400, "limit": 20000})
    assert out["n"] > 0 and max(out["ct"]) <= CUT and out["clipped"] is True
    assert out["limit_end"] == CUT


def test_bars_holdout_run_only_within_its_interval(env):
    lo, hi = _sec("2024-01-02"), _sec("2024-01-06")
    _, out = api.bars(env["app"], {"symbol": "EURUSD", "tf": "M15", "from": CUT - 86400,
                                   "to": CUT + 8 * 86400, "run": RUN_H, "limit": 20000})
    late = [(t, ct) for t, ct in zip(out["t"], out["ct"]) if ct > CUT]
    assert late and all(t >= lo and ct <= hi for t, ct in late)
    assert any(ct <= CUT for ct in out["ct"])                      # 保留段之前照常
    assert not any(CUT < ct and t < lo for t, ct in zip(out["t"], out["ct"]))


# ── 重跑：校驗與命令行組裝 ──────────────────────────────
def _form(**kw):
    f = {"strategy": "ma_cross", "symbol": "EURUSD", "tf": "M15", "start": "2015-01-01",
         "end": "2021-01-01", "cost": "fixed", "spread": 1.2, "slippage": 0.5, "sizing": "risk",
         "risk": 0.5, "balance": 20000, "params": {"fast": 12, "slow": "40", "rr": 1.5},
         "base_run": RUN_A}
    f.update(kw)
    return f


def test_build_argv_exact(env):
    req = jobs.validate(env["app"], _form())
    argv = jobs.build_argv(req, "web-abc", python="/py")
    assert argv == ["/py", "-m", "fx", "backtest", "--strategy", "ma_cross", "--symbol", "EURUSD",
                    "--tf", "M15", "--start", "2015-01-01", "--end", "2021-01-01", "--cost", "fixed",
                    "--spread", "1.2", "--slippage", "0.5",
                    "--risk", "0.5", "--balance", "20000",
                    "--param", "fast=12", "--param", "rr=1.5", "--param", "slow=40",
                    "--tag", "web-abc"]
    req2 = jobs.validate(env["app"], _form(cost="data", spread=None, sizing="fixed", lots=0.3,
                                           risk=None, params={}))
    argv2 = jobs.build_argv(req2, "t", python="/py")
    assert "--spread" not in argv2 and argv2[argv2.index("--lots") + 1] == "0.3"
    assert "--commission" not in argv2 and "--trade-through" not in argv2
    assert "--risk" not in argv2 and "--holdout" not in argv2


def test_default_data_argv_matches_baseline_and_keeps_data_spread_none(env):
    form = _form(cost="data", base_run=None, sizing="fixed", lots=0.3, risk=None, params={})
    form.pop("spread")
    form.pop("slippage")
    req = jobs.validate(env["app"], form)
    argv = jobs.build_argv(req, "baseline", python="/py")
    assert argv == ["/py", "-m", "fx", "backtest", "--strategy", "ma_cross", "--symbol", "EURUSD",
                    "--tf", "M15", "--start", "2015-01-01", "--end", "2021-01-01", "--cost", "data",
                    "--slippage", "0", "--lots", "0.3", "--balance", "20000", "--tag", "baseline"]


def test_web_backtest_uses_process_scoped_default_suppression(env):
    mgr = jobs.JobManager(env["app"], workers=0, runner=lambda *_args: (0, "", ""), python="/py")
    assert mgr.env["FX_WEB_BACKTEST"] == "1"
    mgr.shutdown()


def test_web_cli_ignores_nonzero_global_cost_defaults(monkeypatch, tmp_path):
    from fx import cli

    captured = {}
    bt = {"cost_model": "fixed", "spread_pips": 2.5, "slippage_pips": 0.5,
          "commission_usd_per_lot": 4.0, "trade_through_pips": 1.25,
          "sizing": "fixed", "lots": 0.1, "risk_pct": 1.0,
          "initial_balance": 1000, "warmup_days": 0}
    monkeypatch.setattr(cli.config, "settings", lambda: {"backtest": bt, "segments": SEGMENTS})
    monkeypatch.setattr(cli.config, "data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(cli.config, "path", lambda _name: tmp_path / "runs")
    monkeypatch.setattr(store, "read_m1", lambda *_a, **_k: pd.DataFrame(
        {"time": [pd.Timestamp("2023-12-18", tz="UTC")]}))
    monkeypatch.setattr(cli, "_freeze_status", lambda *_a: None)
    import fx.backtest as backtest
    from fx.backtest import ledger
    monkeypatch.setattr(backtest, "run_backtest", lambda _m1, _strategy, **kw: captured.update(kw) or object())
    monkeypatch.setattr(ledger, "write_run", lambda *_a, **_k: {})
    monkeypatch.setenv("FX_WEB_BACKTEST", "1")
    cli.cmd_backtest(SimpleNamespace(strategy="ma_cross", param=None, tag="webtest", segment=None,
        start="2023-12-18", end="2024-01-01", holdout=False, cost="data", spread=None,
        slippage=0, commission=None, trade_through=None, lots=0.2, risk=None, symbol="EURUSD",
        tf="M15", warmup_days=0, balance=1000, disk_market=None))
    cost = captured["cost"]
    assert cost.mode == "data" and cost.spread_pips is None
    assert cost.commission_usd_per_lot == 0 and cost.trade_through_pips == 0


def test_build_argv_preserves_explicit_spread_and_fixed_zero(env):
    req = jobs.validate(env["app"], _form(cost="data", spread=1.25, base_run=None, params={}))
    argv = jobs.build_argv(req, "explicit", python="/py")
    assert argv[argv.index("--spread") + 1] == "1.25"
    fixed = {**req, "cost": "fixed", "spread": 0}
    fixed_argv = jobs.build_argv(fixed, "zero", python="/py")
    assert fixed_argv[fixed_argv.index("--spread") + 1] == "0"


@pytest.mark.parametrize("field,value", [
    ("commission_usd_per_lot", True), ("commission_usd_per_lot", "0.5"),
    ("trade_through_pips", True), ("trade_through_pips", "1.5"),
    ("spread", True), ("spread", "0.5"), ("spread", "1.5"), ("spread", ""),
    ("slippage", True), ("slippage", "0.5"), ("slippage", ""),
])
def test_cost_fields_reject_bool_and_non_numeric_json_values(env, field, value):
    with pytest.raises(ApiError) as exc:
        jobs.validate(env["app"], _form(**{field: value}))
    assert exc.value.status == 400
    assert field in exc.value.message


def test_numeric_costs_are_retained_in_request_and_argv(env):
    req = jobs.validate(env["app"], _form(spread=1.5, slippage=0.25,
                                           commission_usd_per_lot=0.5, trade_through_pips=1.5))
    assert req["spread"] == 1.5 and req["slippage"] == 0.25
    assert req["commission_usd_per_lot"] == 0.5 and req["trade_through_pips"] == 1.5
    argv = jobs.build_argv(req, "t", python="/py")
    assert argv[argv.index("--spread") + 1] == "1.5"
    assert argv[argv.index("--slippage") + 1] == "0.25"
    assert argv[argv.index("--commission") + 1] == "0.5"
    assert argv[argv.index("--trade-through") + 1] == "1.5"


@pytest.mark.parametrize("source_values,expected", [
    ({"commission_usd_per_lot": 7.25, "trade_through_pips": 1.5}, ("7.25", "1.5")),
    ({}, ("0", "0")),
])
def test_rerun_inherits_source_costs_unless_explicitly_overridden(env, source_values, expected):
    params_path = env["runs"] / RUN_A / "params.json"
    original_text = params_path.read_text(encoding="utf-8")
    original = json.loads(original_text)
    try:
        original.pop("commission_usd_per_lot", None)
        original.pop("trade_through_pips", None)
        original.update(source_values)
        params_path.write_text(json.dumps(original), encoding="utf-8")
        env["app"]._json_cache.clear()
        req = jobs.validate(env["app"], _form())
        argv = jobs.build_argv(req, "t", python="/py")
        if source_values:
            assert argv[argv.index("--commission") + 1] == expected[0]
            assert argv[argv.index("--trade-through") + 1] == expected[1]
        else:
            assert "--commission" not in argv and "--trade-through" not in argv

        explicit = jobs.validate(env["app"], _form(commission_usd_per_lot=2.0, trade_through_pips=0.25))
        explicit_argv = jobs.build_argv(explicit, "t", python="/py")
        assert explicit_argv[explicit_argv.index("--commission") + 1] == "2"
        assert explicit_argv[explicit_argv.index("--trade-through") + 1] == "0.25"
    finally:
        params_path.write_text(original_text, encoding="utf-8")
        env["app"]._json_cache.clear()


def test_non_rerun_submission_freezes_default_costs(env, monkeypatch):
    from fx.data import config as data_config
    monkeypatch.setattr(data_config, "settings", lambda: {"backtest": {
        "commission_usd_per_lot": 3.5, "trade_through_pips": 0.75,
    }})
    mgr = jobs.JobManager(env["app"], workers=0, runner=lambda *_args: (0, "", ""), python="/py")
    result = mgr.submit(_form(base_run=None))
    assert result["request"]["commission_usd_per_lot"] == 3.5
    assert result["request"]["trade_through_pips"] == 0.75
    argv = mgr.jobs[result["id"]]["argv"]
    assert argv[argv.index("--commission") + 1] == "3.5"
    assert argv[argv.index("--trade-through") + 1] == "0.75"
    mgr.shutdown()


@pytest.mark.parametrize("kw", [{"end": "2024-01-02"}, {"start": "2024-01-01", "end": "2024-06-01"},
                                {"end": "2026-01-01"}, {"start": "2023-06-01", "end": "2025-01-01"}])
def test_holdout_dates_refused(env, kw):
    with pytest.raises(ApiError) as e:
        jobs.validate(env["app"], _form(**kw))
    assert e.value.status == 400 and "保留段" in e.value.message


def test_end_exactly_at_validate_start_allowed(env):
    # 調優段止於 2021-01-01（不含）：end 恰等於驗證段起點可跑；end 等於保留段起點(2024-01-01)會跨進驗證段，被拒
    assert jobs.validate(env["app"], _form(start="2020-12-01", end="2021-01-01"))["end"] == "2021-01-01"
    with pytest.raises(ApiError) as e:
        jobs.validate(env["app"], _form(start="2023-01-01", end="2024-01-01"))
    assert e.value.status == 400 and "驗證段" in e.value.message


@pytest.mark.parametrize("kw", [
    {"strategy": "nope"}, {"symbol": "../x"}, {"tf": "M1"}, {"tf": "W1"}, {"start": "2015/01/01"},
    {"start": "2021-01-01", "end": "2020-01-01"}, {"start": "2015-02-30"}, {"cost": "zero"},
    {"cost": "fixed", "spread": None}, {"spread": -1}, {"slippage": "abc"}, {"sizing": "kelly"},
    {"risk": 0}, {"risk": 1e9}, {"balance": float("inf")}, {"params": {"fast": 40, "slow": 10}},
    {"params": {"nope": 1}}, {"params": {"fast": 10.5}}, {"params": {"fast": True}},
    {"params": {"fast; rm": 1}}, {"base_run": "../etc"}, {"risk": True}])
def test_bad_forms_refused(env, kw):
    with pytest.raises(ApiError) as e:
        jobs.validate(env["app"], _form(**kw))
    assert e.value.status in (400, 404)


class FakeRunner:
    """替身：記下命令行，按需阻塞，然後假裝寫出結果目錄。"""

    def __init__(self, runs_dir, block=False):
        self.runs_dir = Path(runs_dir)
        self.calls, self.running, self.peak = [], 0, 0
        self.gate = threading.Event()
        if not block:
            self.gate.set()
        self.lock = threading.Lock()

    def __call__(self, argv, env, cwd, on_start=None):
        with self.lock:
            self.calls.append((argv, env))
            self.running += 1
            self.peak = max(self.peak, self.running)
        self.gate.wait(10)
        with self.lock:
            self.running -= 1
        if "--slippage" in argv and argv[argv.index("--slippage") + 1] == "9":
            return 1, "", "回測失敗：故意的"
        tag = argv[argv.index("--tag") + 1]
        rid = f"20200101-000000_ma_cross_EURUSD_M15_{tag}"
        (self.runs_dir / rid).mkdir()
        def option(name, default=None):
            return argv[argv.index(name) + 1] if name in argv else default
        params = {"cost_model": option("--cost", "data"),
                  "spread_pips": (float(option("--spread")) if option("--spread") is not None else None),
                  "slippage_pips": float(option("--slippage", "0")),
                  "commission_usd_per_lot": float(option("--commission", "0")),
                  "trade_through_pips": float(option("--trade-through", "0")),
                  "initial_balance": float(option("--balance", "0")),
                  "sizing": "risk" if "--risk" in argv else "fixed",
                  "risk_pct": float(option("--risk")) if "--risk" in argv else None,
                  "lots": float(option("--lots")) if "--lots" in argv else None}
        (self.runs_dir / rid / "params.json").write_text(json.dumps(params))
        (self.runs_dir / rid / "summary.json").write_text("{}")
        return 0, f"已寫 {self.runs_dir / rid}（讀數據 0.1s，回測 0.1s）\n", ""


def _wait(mgr, jid, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = mgr.get(jid)
        if j["status"] in ("done", "failed"):
            return j
        time.sleep(0.05)
    raise AssertionError(f"任務 {jid} 超時：{mgr.get(jid)}")


def test_jobs_queue_at_most_two(env, tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)
    fake = FakeRunner(runs, block=True)
    mgr = jobs.JobManager(app, runner=fake, python="/py")
    ids = [mgr.submit(_form(base_run=None, slippage=i / 10))["id"] for i in range(4)]
    time.sleep(0.3)
    st = [mgr.get(i)["status"] for i in ids]
    assert st.count("running") == 2 and st.count("queued") == 2
    fake.gate.set()
    done = [_wait(mgr, i) for i in ids]
    assert all(j["status"] == "done" and j["run_id"].endswith(j["id"]) for j in done)
    assert fake.peak == 2
    argv, envv = fake.calls[0]
    assert envv["FX_RUNS_DIR"] == str(runs.resolve()) and "--holdout" not in argv
    mgr.shutdown()


def test_jobs_failure_and_holdout_never_reaches_runner(env, tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)
    fake = FakeRunner(runs)
    mgr = jobs.JobManager(app, runner=fake, python="/py")
    j = _wait(mgr, mgr.submit(_form(base_run=None, slippage=9))["id"])
    assert j["status"] == "failed" and "故意的" in j["message"]
    with pytest.raises(ApiError):
        mgr.submit(_form(base_run=None, end="2024-03-01"))
    assert len(fake.calls) == 1 and mgr.list()[0]["id"] == j["id"]
    mgr.shutdown()


@pytest.mark.parametrize("field,expected_mismatch", [("spread", "spread_pips"),
                                                      ("slippage", "slippage_pips")])
def test_jobs_reject_successful_run_with_mismatched_recorded_cost(env, tmp_path, field, expected_mismatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)

    def runner(argv, _env, _cwd, on_start=None):
        tag = argv[argv.index("--tag") + 1]
        rid = f"20200101-000000_ma_cross_EURUSD_M15_{tag}"
        run_dir = runs / rid
        run_dir.mkdir()
        params = {
            "cost_model": "fixed",
            "spread_pips": 2.0 if field == "spread" else 1.2,
            "slippage_pips": 2.0 if field == "slippage" else 0.5,
            # Legacy outputs omit these fields; the verifier treats them as zero.
        }
        (run_dir / "params.json").write_text(json.dumps(params), encoding="utf-8")
        (run_dir / "summary.json").write_text("{}", encoding="utf-8")
        return 0, f"已寫 {run_dir}（完成）\n", ""

    mgr = jobs.JobManager(app, runner=runner, python="/py", workers=1)
    try:
        form = _form(base_run=None, commission_usd_per_lot=0.0, trade_through_pips=0.0)
        job = _wait(mgr, mgr.submit(form)["id"])
        assert job["status"] == "failed"
        assert job["run_id"] is None
        assert expected_mismatch in job["message"]
    finally:
        mgr.shutdown()


@pytest.mark.parametrize("missing,commission,through,accepted,expected", [
    (["cost_model"], 0.0, 0.0, False, "cost"),
    (["spread_pips"], 0.0, 0.0, False, "spread"),
    (["slippage_pips"], 0.0, 0.0, False, "slippage"),
    (["commission_usd_per_lot", "trade_through_pips"], 0.0, 0.0, True, None),
    (["commission_usd_per_lot", "trade_through_pips"], 2.0, 0.0, False, "commission_usd_per_lot"),
    (["commission_usd_per_lot", "trade_through_pips"], 0.0, 1.5, False, "trade_through_pips"),
])
def test_jobs_cost_field_presence_acceptance(env, tmp_path, missing, commission, through, accepted, expected):
    runs = tmp_path / "runs"
    runs.mkdir()
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)

    def runner(argv, _env, _cwd, on_start=None):
        tag = argv[argv.index("--tag") + 1]
        run_dir = runs / f"20200101-000000_ma_cross_EURUSD_M15_{tag}"
        run_dir.mkdir()
        params = {"cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
                  "commission_usd_per_lot": commission, "trade_through_pips": through,
                  "initial_balance": 20000.0, "sizing": "risk", "risk_pct": 0.5, "lots": None}
        for field in missing:
            params.pop(field)
        (run_dir / "params.json").write_text(json.dumps(params), encoding="utf-8")
        (run_dir / "summary.json").write_text("{}", encoding="utf-8")
        return 0, f"已寫 {run_dir}（完成）\n", ""

    mgr = jobs.JobManager(app, runner=runner, python="/py", workers=1)
    try:
        form = _form(cost="data", spread=None, slippage=0, base_run=None,
                     commission_usd_per_lot=commission, trade_through_pips=through)
        job = _wait(mgr, mgr.submit(form)["id"])
        if accepted:
            assert job["status"] == "done", job["message"]
            assert job["run_id"] is not None
        else:
            assert job["status"] == "failed"
            assert job["run_id"] is None
            assert expected in job["message"]
    finally:
        mgr.shutdown()


def test_shutdown_does_not_report_interrupted_backtest_as_success(env, tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)
    fake = FakeRunner(runs, block=True)
    mgr = jobs.JobManager(app, runner=fake, python="/py", workers=1)
    jid = mgr.submit(_form(base_run=None))["id"]
    deadline = time.time() + 5
    while not fake.calls and time.time() < deadline:
        time.sleep(0.01)
    assert fake.calls
    # A fake runner has no Popen handle to terminate. Its eventual zero exit
    # still must not turn a shutdown-interrupted task into a success.
    mgr.shutdown()
    fake.gate.set()
    result = _wait(mgr, jid)
    assert result["status"] == "failed"
    assert "已停止" in result["message"]


def test_shutdown_reaps_process_registered_after_shutdown_snapshot(env, tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)
    entered = threading.Event()
    release = threading.Event()

    class Child:
        def __init__(self):
            self.terminated = False
            self.waited = False
        def terminate(self): self.terminated = True
        def wait(self, timeout=None): self.waited = True
        def kill(self): raise AssertionError("late child should terminate cleanly")

    child = Child()

    def late_runner(argv, envv, cwd, on_start=None):
        entered.set()
        release.wait(5)
        on_start(child)
        return 0, "", ""

    mgr = jobs.JobManager(app, runner=late_runner, python="/py", workers=1)
    jid = mgr.submit(_form(base_run=None))["id"]
    assert entered.wait(3)
    stopper = threading.Thread(target=mgr.shutdown)
    stopper.start()
    deadline = time.time() + 3
    while not mgr._stopping and time.time() < deadline:
        time.sleep(0.01)
    release.set()
    stopper.join(8)
    assert not stopper.is_alive()
    assert child.terminated and child.waited
    assert mgr.get(jid)["status"] == "failed"
    with pytest.raises(ApiError, match="正在停止"):
        mgr.submit(_form(base_run=None))


# ── 真實命令行端到端（合成數據）────────────────────────
def test_rerun_end_to_end_with_real_cli(env, tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    real_log = config.ROOT / "holdout_usage.log"           # 子進程寫不寫真日誌：比對前後內容
    before = real_log.read_bytes() if real_log.exists() else None
    app = App(runs_dir=runs, data_dir=env["data"], segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)
    tune_data = tmp_path / "tune_data"                     # 調優段合成數據（驗證段只留給篩選）
    store.merge_write(tune_data, "EURUSD", random_walk_m1(start="2020-12-07", days=28, seed=3))
    derived.build(tune_data, "EURUSD", log=lambda *a: None)
    app = App(runs_dir=runs, data_dir=tune_data, segments=SEGMENTS, symbols=config.symbols(),
              registry=REGISTRY)
    mgr = jobs.JobManager(app)
    form = _form(start="2020-12-14", end="2021-01-01", tf="M15", cost="data", spread=None,
                 sizing="fixed", lots=0.2, risk=None, balance=5000, slippage=0.3,
                 params={"fast": 4, "slow": 9}, base_run=None)
    form.pop("spread")
    j = _wait(mgr, mgr.submit(form)["id"], timeout=120)
    assert j["status"] == "done", j["message"]
    st, d = api.run_detail(app, j["run_id"])
    p = d["params"]
    assert p["strategy_params"]["fast"] == 4 and p["strategy_params"]["slow"] == 9
    assert p["timeframe"] == "M15" and p["lots"] == 0.2 and p["initial_balance"] == 5000
    assert p["slippage_pips"] == 0.3 and p["cost_model"] == "data" and p["holdout"] is False
    assert p["spread_pips"] is None
    assert p["start"].startswith("2020-12-14") and p["end"].startswith("2021-01-01")
    assert p["tag"] == f"web-{j['id']}" and p["strategy_key"] == "ma_cross"
    assert (real_log.read_bytes() if real_log.exists() else None) == before
    mgr.shutdown()


def test_cli_tag_validated():
    from fx import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["backtest", "--start", "2015-01-01", "--end", "2015-02-01", "--tag", "../x"])
    assert "--tag" in str(e.value)


def test_config_path_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("FX_RUNS_DIR", str(tmp_path))
    assert config.path("runs_dir") == tmp_path
    monkeypatch.delenv("FX_RUNS_DIR")
    assert config.path("runs_dir") == config.ROOT / "runs"


# ── HTTP 層 ─────────────────────────────────────────────
@pytest.fixture(scope="module")
def srv(env):
    # strategies_dir 必須指到臨時目錄：不給的話 make_server 會在倉庫真的 strategies/ 上建策略生成隊列，
    # 啟動時把正在運行的真實生成任務標成「中斷」。
    sdir = env["root"] / "strategies"
    sdir.mkdir(exist_ok=True)
    s = make_server(0, runs_dir=env["runs"], data_dir=env["data"], segments=SEGMENTS,
                    runner=FakeRunner(env["root"] / "unused"), strategies_dir=sdir)
    assert s.server_address[0] == "127.0.0.1"
    th = threading.Thread(target=s.serve_forever, daemon=True)
    th.start()
    yield s
    s.shutdown()
    s.jobs.shutdown()
    s.server_close()


def _req(srv, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    h = {"Host": f"127.0.0.1:{srv.server_address[1]}", **(headers or {})}
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def test_deep_research_promotion_get_and_confirmed_post(srv, monkeypatch):
    from types import SimpleNamespace

    code, batch_id = "example", "0123456789ab"
    path = f"/api/optimize/{code}/{batch_id}/promotion"
    calls = []

    def submit(strategy, batch, candidate):
        calls.append((strategy, batch, candidate))
        return {"state": "queued", "formal_usable": False}

    monkeypatch.setattr(srv.formal_tuning, "promotions", SimpleNamespace(
        get=lambda strategy, batch: {"state": "none", "code": strategy, "batch_id": batch}, submit=submit),
        raising=False)
    status, response = _req(srv, "GET", path)
    assert status == 200 and json.loads(response) == {"state": "none", "code": code, "batch_id": batch_id}
    payload = {"case_id": "129", "version": 2, "sheet_sha256": "1" * 64, "code_sha256": "2" * 64}
    headers = {"Content-Type": "application/json"}
    assert _req(srv, "POST", path, json.dumps(payload), headers)[0] == 403
    assert not calls
    status, response = _req(srv, "POST", path, json.dumps(payload), {**headers, "X-FX-Token": srv.token})
    assert status == 202 and json.loads(response) == {"state": "queued", "formal_usable": False}
    assert calls == [(code, batch_id, payload)]


def test_http_routes(srv):
    st, b = _req(srv, "GET", "/api/runs")
    assert st == 200 and len(json.loads(b)["runs"]) == 2
    st, b = _req(srv, "GET", f"/api/runs/{RUN_A}")
    assert st == 200 and json.loads(b)["run_id"] == RUN_A
    st, b = _req(srv, "GET", f"/api/runs/{RUN_A}/trades")
    assert st == 200 and json.loads(b)["trades"]
    st, _ = _req(srv, "GET", "/api/meta")
    assert st == 200
    st, b = _req(srv, "GET", f"/api/bars?symbol=EURUSD&tf=M15&from={_sec('2023-12-19')}&to={_sec('2023-12-20')}")
    assert st == 200 and json.loads(b)["n"] == 96
    st, b = _req(srv, "GET", "/")
    assert st == 200 and "<html" in b.decode("utf-8").lower()


def _req_h(srv, path, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    c.request("GET", path, headers={"Host": f"127.0.0.1:{srv.server_address[1]}", **(headers or {})})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, dict(r.getheaders()), data


def test_static_fingerprints_and_revalidation(srv):
    """index.html 引用的腳本帶內容指紋；頁面和前端文件 no-cache + ETag（沒變回 304），API 不緩存。"""
    import hashlib
    import re as _re
    from fx.web.server import STATIC_DIR
    st, h, b = _req_h(srv, "/")
    html = b.decode("utf-8")
    want = hashlib.sha256((STATIC_DIR / "js" / "run.js").read_bytes()).hexdigest()[:12]
    assert f'src="/static/js/run.js?v={want}"' in html and h["Cache-Control"] == "no-cache"
    assert _re.search(r'src="/static/vendor/[^"?]+\.js"', html)          # vendor 文件名已帶版本，不加指紋
    st, h, b = _req_h(srv, f"/static/js/run.js?v={want}")
    assert st == 200 and h["Cache-Control"] == "no-cache" and h["ETag"]
    st, h2, b2 = _req_h(srv, "/static/js/run.js", {"If-None-Match": h["ETag"]})
    assert st == 304 and b2 == b""
    st, h3, _ = _req_h(srv, "/static/js/run.js", {"If-None-Match": '"stale"'})
    assert st == 200
    st, h4, _ = _req_h(srv, "/api/runs")
    assert h4["Cache-Control"] == "no-store" and "ETag" not in h4


@pytest.mark.parametrize("path", ["/api/runs/..%2F..%2Fsrc", "/api/runs/../../etc/passwd",
                                  "/static/../api.py", "/static/..%2Fapi.py", "/static/%2e%2e/server.py",
                                  "/../../.env", "/static//etc/passwd", "/api/runs/%2Fetc%2Fpasswd/trades",
                                  "/api/bars?symbol=..%2F..&tf=M15&from=1&to=2"])
def test_http_traversal(srv, path):
    st, b = _req(srv, "GET", path)
    assert st in (400, 404)
    assert b"OANDA" not in b and b"import" not in b


def test_http_host_and_post_guards(srv):
    st, _ = _req(srv, "GET", "/api/runs", headers={"Host": "evil.example:8801"})
    assert st == 403
    body = json.dumps(_form(base_run=None)).encode()
    st, _ = _req(srv, "POST", "/api/jobs", body,
                 {"Content-Type": "text/plain", "X-FX-Token": srv.token})
    assert st == 415
    st, b = _req(srv, "POST", "/api/jobs", json.dumps(_form(end="2024-02-01")).encode(),
                 {"Content-Type": "application/json", "X-FX-Token": srv.token})
    assert st == 400 and "保留段" in json.loads(b)["error"]
    st, b = _req(srv, "GET", "/api/bars?symbol=EURUSD&tf=M15&from=%d&to=%d" % (CUT, CUT + 3600))
    assert st == 403


def test_serve_refuses_8770():
    from fx import cli
    with pytest.raises(SystemExit):
        cli.main(["serve", "--port", "8770"])
