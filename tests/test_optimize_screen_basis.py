"""優化器的篩選口徑：固定 screen.lots 手、數據點差、滑點 0；每組另記篩選同一函數算的點數成績。"""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from fx.backtest import run_backtest
from fx.data import config
from fx.screen.core import metrics as screen_metrics
from fx.strategies.loader import load_class
from fx.stratgen.freeze import freeze, freeze_status
from fx.stratgen.lint import lint
from fx.stratgen.verify import verify
from fx.web.api import ApiError, App
from fx.web.jobs import JobManager
from fx.web.optimize_manager import Optimizer
from conftest import random_walk_m1
from screen_util import freeze_now, make_strategy
from stratgen_util import SYNTH_TUNE, copy_demo

BODY = {"mode": "manual", "basis": "screen", "values": {"fast": [8, 12]},
        "start": "2024-01-01", "end": "2025-01-01", "client_ref": "tb-abc-ma_cross_demo-grid"}


@pytest.fixture
def queue(tmp_path):
    d = copy_demo(tmp_path / "strategies")
    m1 = random_walk_m1(start="2024-03-01", days=5, seed=21)
    assert verify(d, "2024-03-04", "2024-03-06", m1=m1, segments=SYNTH_TUNE, spec=config.symbol("EURUSD"),
                  lint_report=lint(d), progress=lambda *_: None)["passed"]
    freeze(d)
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SYNTH_TUNE,
              symbols=config.symbols(), registry={}, strategies_dir=d.parent)
    app.runs_dir.mkdir()
    jobs = JobManager(app)
    q = Optimizer(jobs)
    q._ensure_thread = lambda: None
    yield q
    q.close()
    jobs.shutdown()


def test_screen_basis_requests_fixed_lots_and_records_client_ref(queue):
    out = queue.submit("ma_cross_demo", dict(BODY))
    assert out["basis"] == "screen" and out["client_ref"] == BODY["client_ref"]
    lots = config.settings()["screen"]["lots"]
    batch = json.loads((queue.root / out["id"] / "batch.json").read_text(encoding="utf-8"))
    assert batch["lots"] == lots
    for case in batch["cases"]:
        req = case["request"]
        assert (req["sizing"], req["size"], req["cost"], req["spread"], req["slippage"]) == \
            ("fixed", lots, "data", None, 0.0)
        assert req["commission_usd_per_lot"] == 0.0
        assert req["trade_through_pips"] == 0.0
    assert [c["params"]["fast"] for c in batch["cases"]] == [10, 8, 12]   # 基準永遠在第一組
    listed = queue.describe("ma_cross_demo")["batches"]
    assert listed[0]["client_ref"] == BODY["client_ref"]
    # 預設仍是原來的美元口徑
    legacy = queue.submit("ma_cross_demo", {**BODY, "basis": "usd", "client_ref": None})
    legacy_batch = json.loads((queue.root / legacy["id"] / "batch.json").read_text(encoding="utf-8"))
    assert legacy_batch["cases"][0]["request"]["sizing"] == config.settings()["backtest"]["sizing"]


def test_frozen_strategy_with_internal_fields_keeps_parameters_through_execution(queue):
    directory = make_strategy(queue.app.strategies_dir, "internal_fields", frozen=False)
    source = directory / "strategy.py"
    code = source.read_text(encoding="utf-8").replace("self.params", "self.execution_settings")
    code = code.replace("        self.execution_settings = p", """        if p["entry_hour"] == 11 and p["stop_pips"] > 30:
            raise ValueError("incompatible parameters")
        self.execution_settings = p""")
    source.write_text(code, encoding="utf-8")
    freeze_now(directory)
    defaults = {"entry_hour": 8, "stop_pips": 20.0, "hold": 1}
    body = {**BODY, "values": {"entry_hour": [8, 11], "stop_pips": [12.5, 40]}, "client_ref": None}
    submitted = queue.submit(directory.name, body)
    batch = queue.app.load_json(queue.root / submitted["id"] / "batch.json")
    assert batch["cases"][0]["baseline"] and batch["cases"][0]["params"] == defaults
    assert len(batch["cases"]) == 5
    snapshot = queue.root / submitted["id"] / "strategies" / directory.name
    factory = load_class(snapshot)
    for case in batch["cases"]:
        if case["params"]["entry_hour"] == 11 and case["params"]["stop_pips"] == 40:
            assert case["status"] == "failed" and "incompatible parameters" in case["message"]
            continue
        params = case["request"]["params"]
        assert case["status"] == "queued" and params == case["params"]
        assert all(type(params[k]) is type(v) for k, v in defaults.items())
        assert factory(**params).params == params  # Same check as the remote artifact verifier.
    strategy = factory(stop_pips=12.5)
    result = run_backtest(random_walk_m1(start="2024-03-01", days=5, seed=21), strategy,
                          symbol="EURUSD", spec=config.symbol("EURUSD"), timeframe="H1",
                          start="2024-03-04", end="2024-03-06", segments=SYNTH_TUNE)
    assert result.params["strategy_params"] == {**defaults, "stop_pips": 12.5}
    assert factory().params == defaults
    # Local CLI parses integral float spellings as an int; the remote request retains the float.
    assert type(factory(stop_pips=40).params["stop_pips"]) is float
    assert type(factory(entry_hour=8.0).params["entry_hour"]) is int

    for invalid in ({"hold": [2]}, {"entry_hour": [23]}, {"entry_hour": [2.5]},
                    {"entry_hour": [True]}, {"made_up": [2]}):
        with pytest.raises(ApiError):
            queue.submit(directory.name, {**body, "values": invalid})
    usd = queue.submit(directory.name, {"mode": "auto", "start": BODY["start"], "end": BODY["end"]})
    assert usd["basis"] == "usd" and usd["cases"][0]["params"] == defaults
    assert any(c["status"] == "queued" and not c["baseline"] for c in usd["cases"])


@pytest.mark.parametrize("separate_manager", [False, True])
def test_concurrent_retry_adopts_same_frozen_optimizer_batch(queue, monkeypatch, separate_manager):
    code = "ma_cross_demo"
    frozen = freeze_status(queue.app.strategies_dir / code)
    identity = {k: frozen[k] for k in ("version", "sheet_sha256", "code_sha256")}
    body = {**BODY, **{"expected_" + k: v for k, v in identity.items()}}
    start = Barrier(2)
    second = Optimizer(queue.jobs) if separate_manager else queue
    monkeypatch.setattr(second, "_ensure_thread", lambda: None)
    def submit(manager):
        start.wait(timeout=5)
        return manager.submit(code, body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(submit, (queue, second))
    assert a["id"] == b["id"] and len(list(queue._batches())) == 1
    assert all(a[k] == v for k, v in identity.items())
    assert queue.occupied_workers() == {"local"}
    with pytest.raises(ApiError, match="client_ref"):
        queue.submit(code, {**body, "values": {"fast": [6, 8, 12]}})
    with pytest.raises(ApiError, match="凍結版本"):
        queue.submit(code, {**body, "expected_version": frozen["version"] + 1})
    with pytest.raises(ApiError, match="凍結指紋"):
        queue.submit(code, {**body, "expected_sheet_sha256": "0" * 64})
    assert len(list(queue._batches())) == 1


@pytest.mark.parametrize(("patch", "msg"), [
    ({"basis": "pips"}, "basis"),
    ({"mode": "auto"}, "手動網格"),
    ({"timeframes": ["H1"]}, "判定週期"),
    ({"client_ref": "bad ref!"}, "client_ref"),
    ({"start": "2015-01-01"}, "調參段"),
])
def test_screen_basis_rejects_out_of_scope_requests(queue, patch, msg):
    with pytest.raises(ApiError, match=msg):
        queue.submit("ma_cross_demo", {**BODY, **patch})


@pytest.mark.parametrize("depleted", [False, True])
def test_screen_basis_case_records_pip_metrics_from_screen_function(queue, monkeypatch, depleted):
    from fx.web import optimize_manager, optimize_remote

    out = queue.submit("ma_cross_demo", dict(BODY))
    batch = json.loads((queue.root / out["id"] / "batch.json").read_text(encoding="utf-8"))
    batch["worker"] = "windows-test"
    # Persisted queued screen batches must not retain legacy global transaction costs.
    for case in batch["cases"]:
        case["request"]["commission_usd_per_lot"] = 9.0
        case["request"]["trade_through_pips"] = 0.7
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"windows-test": object()})
    monkeypatch.setattr(optimize_manager, "probe", lambda *_a, **_k: {"status": "worker_ready"})
    loss = -10031.0 if depleted else -5.0
    event = {"time": "2024-10-15T17:40:00+00:00", "balance": -1, "trade_id": 2, "partial_exit": False}
    trades = [{"pnl_usd": 30.0, "pnl_pips": 3.0, "size_factor": 1.0, "partial_exits": []},
              {"pnl_usd": loss, "pnl_pips": loss / 5, "size_factor": 0.5, "partial_exits": [{"x": 1}]}]

    def fake_remote(host, request, root, app, tag, *, cancel_event=None):
        assert request["commission_usd_per_lot"] == 0.0
        assert request["trade_through_pips"] == 0.0
        run_id = f"20260101-000000_x_{tag}"
        d = app.runs_dir / run_id
        d.mkdir()
        sizing = request["sizing"]
        size = request["size"]
        (d / "params.json").write_text(json.dumps({
            "cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
            "initial_balance": request["balance"], "sizing": sizing,
            "risk_pct": size if sizing == "risk" else None,
            "lots": size if sizing == "fixed" else None,
        }), encoding="utf-8")
        summary = {"n_trades": 2, "net_pnl_usd": 30 + loss, "n_rejects": 1}
        if depleted:
            summary["balance_depletion"] = event
        (d / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        (d / "trades.json").write_text(json.dumps(trades), encoding="utf-8")
        return run_id

    monkeypatch.setattr(optimize_remote, "run_remote", fake_remote)
    queue._run_batch(batch)
    done = queue.get("ma_cross_demo", out["id"])
    assert done["status"] == "done"
    want = screen_metrics({"trades": [{"pnl_usd": 30.0, "pnl_pips": 3.0, "size_factor": 1.0, "n_partials": 0},
                                      {"pnl_usd": loss, "pnl_pips": loss / 5, "size_factor": 0.5, "n_partials": 1}],
                           "n_rejects": 1}, config.symbols()["EURUSD"], config.settings()["screen"]["lots"])
    saved = json.loads((queue.root / out["id"] / "batch.json").read_text(encoding="utf-8"))
    for case in done["cases"]:
        assert case["status"] == "done" and {k: case["pips"][k] for k in want} == pytest.approx(want)
        assert case["summary"]["net_pnl_usd"] == 30 + loss
        if depleted:
            assert case["summary"]["balance_depletion"] == case["pips"]["balance_depletion"] == event
            assert "耗盡" in case["message"]
        assert case["costs"] == {"commission_usd_per_lot": 0.0, "trade_through_pips": 0.0}
    for case in saved["cases"]:
        assert case["request"]["commission_usd_per_lot"] == 0.0
        assert case["request"]["trade_through_pips"] == 0.0
    assert want["expectancy_pips"] == pytest.approx((30 + loss) / 2 / 10)


def test_registered_fixed_parameter_grid_runs_only_the_frozen_baseline(queue):
    """空核心（無可調數值參數）的事前登記網格：只排凍結預設值一組；續送同 client_ref 沿用原批次。"""
    ref = "tb-0123456789ab-ma_cross_demo-grid"
    out = queue.submit("ma_cross_demo", {**BODY, "values": {}, "client_ref": ref})
    batch = json.loads((queue.root / out["id"] / "batch.json").read_text(encoding="utf-8"))
    assert [(c["baseline"], c["status"], c["params"]["fast"]) for c in batch["cases"]] == [(True, "queued", 10)]
    assert queue.submit("ma_cross_demo", {**BODY, "values": {}, "client_ref": ref})["id"] == out["id"]
    for body in ({**BODY, "values": {}, "client_ref": None},
                 {**BODY, "values": {}, "client_ref": "tb-0123456789ab-ma_cross_demo-scan-rr"},
                 {**BODY, "values": {}, "client_ref": "tb-0123456789ab-other-grid"},
                 {**BODY, "values": {}, "basis": "usd", "client_ref": "research-1"}):
        with pytest.raises(ApiError, match="至少選一個"):
            queue.submit("ma_cross_demo", body)
