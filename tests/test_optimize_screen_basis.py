"""優化器的篩選口徑：固定 screen.lots 手、數據點差、滑點 0；每組另記篩選同一函數算的點數成績。"""
import json

import pytest

from fx.data import config
from fx.screen.core import metrics as screen_metrics
from fx.stratgen.freeze import freeze
from fx.stratgen.lint import lint
from fx.stratgen.verify import verify
from fx.web.api import ApiError, App
from fx.web.jobs import JobManager
from fx.web.optimize_manager import Optimizer
from conftest import random_walk_m1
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


def test_screen_basis_case_records_pip_metrics_from_screen_function(queue, monkeypatch):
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
    trades = [{"pnl_usd": 30.0, "pnl_pips": 3.0, "size_factor": 1.0, "partial_exits": []},
              {"pnl_usd": -5.0, "pnl_pips": -1.0, "size_factor": 0.5, "partial_exits": [{"x": 1}]}]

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
        (d / "summary.json").write_text(json.dumps({"n_trades": 2, "net_pnl_usd": 25.0, "n_rejects": 1}),
                                        encoding="utf-8")
        (d / "trades.json").write_text(json.dumps(trades), encoding="utf-8")
        return run_id

    monkeypatch.setattr(optimize_remote, "run_remote", fake_remote)
    queue._run_batch(batch)
    done = queue.get("ma_cross_demo", out["id"])
    assert done["status"] == "done"
    want = screen_metrics({"trades": [{"pnl_usd": 30.0, "pnl_pips": 3.0, "size_factor": 1.0, "n_partials": 0},
                                      {"pnl_usd": -5.0, "pnl_pips": -1.0, "size_factor": 0.5, "n_partials": 1}],
                           "n_rejects": 1}, config.symbols()["EURUSD"], config.settings()["screen"]["lots"])
    saved = json.loads((queue.root / out["id"] / "batch.json").read_text(encoding="utf-8"))
    for case in done["cases"]:
        assert case["pips"] == pytest.approx(want)
        assert case["summary"]["net_pnl_usd"] == 25.0          # 美元成績照舊
        assert case["costs"] == {"commission_usd_per_lot": 0.0, "trade_through_pips": 0.0}
    for case in saved["cases"]:
        assert case["request"]["commission_usd_per_lot"] == 0.0
        assert case["request"]["trade_through_pips"] == 0.0
    assert want["expectancy_pips"] == pytest.approx(1.25)        # 1 手 EURUSD：每點 10 美元；(30−5)÷2÷10
