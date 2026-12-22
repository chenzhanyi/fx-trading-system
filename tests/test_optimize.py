"""Optimization queue persistence, scope and candidate generation."""
import json
import multiprocessing
import os
import shutil
import queue as queues
import threading
import time
from types import SimpleNamespace

import pytest

from fx.data import config
from fx.stratgen.freeze import current_hashes
from fx.stratgen.lint import lint
from fx.stratgen.verify import verify
from fx.web.api import ApiError, App
from fx.web.jobs import JobManager
from fx.web.optimize import make_cases
from fx.web.optimize_manager import Optimizer
from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo, edit


def test_auto_samples_timeframes_switches_and_sma():
    params = [
        {"name": "sma", "default": 10, "lo": 2, "hi": 30, "is_int": True},
        {"name": "filter", "default": True, "choices": [False, True]},
    ]
    cases = make_cases(params, ["M15", "H1"], "M15", {"mode": "auto"}, max_cases=8)
    assert cases == make_cases(params, ["M15", "H1"], "M15", {"mode": "auto"}, max_cases=8)
    assert len(cases) == 8
    assert cases[0] == {"baseline": True, "tf": "M15", "params": {"sma": 10, "filter": True}}
    assert any(c["tf"] == "H1" for c in cases)
    assert any(c["params"]["filter"] is False for c in cases)
    assert any(c["params"]["sma"] != 10 for c in cases)
    with pytest.raises(ApiError, match="不在允許"):
        make_cases(params, ["M15"], "M15", {"values": {"filter": [0]}})


@pytest.mark.parametrize("basis", ["usd", "screen"])
def test_optimizer_cost_capture_argv_and_remote_settings_parity(tmp_path, monkeypatch, basis):
    import json

    from fx.web.jobs import build_argv
    from fx.web.optimize_remote import _remote_settings
    from fx.web import optimize_manager
    from screen_util import make_strategy

    strategy_dir = make_strategy(tmp_path / "strategies", "cost_probe")
    app = App(tmp_path / "runs", tmp_path / "data", SYNTH_TUNE, config.symbols(), {},
              strategies_dir=strategy_dir.parent)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    queue._ensure_thread = lambda: None
    st = json.loads(json.dumps(config.settings()))
    st["backtest"]["commission_usd_per_lot"] = 7.25
    st["backtest"]["trade_through_pips"] = 0.4
    monkeypatch.setattr(optimize_manager, "settings", lambda: st)
    body = {"mode": "manual", "basis": basis, "values": {"entry_hour": [9]},
            "start": "2024-01-01", "end": "2024-02-01"}
    try:
        out = queue.submit("cost_probe", body)
        batch = json.loads((queue.root / out["id"] / "batch.json").read_text(encoding="utf-8"))
        request = batch["cases"][0]["request"]
        argv = build_argv(request, "opt-test", python="python")
        expected_commission, expected_through = ((7.25, 0.4) if basis == "usd" else (0.0, 0.0))
        if basis == "screen":
            assert "--commission" not in argv and "--trade-through" not in argv
        else:
            assert float(argv[argv.index("--commission") + 1]) == expected_commission
            assert float(argv[argv.index("--trade-through") + 1]) == expected_through
        backtest = _remote_settings(request, [], 30)["backtest"]
        assert backtest["commission_usd_per_lot"] == expected_commission
        assert backtest["trade_through_pips"] == expected_through
    finally:
        queue.close()
        jobs.shutdown()
    assert "commission_usd_per_lot" not in _remote_settings({}, [], 30)["backtest"]
    assert "trade_through_pips" not in _remote_settings({}, [], 30)["backtest"]


def test_remote_artifact_cost_verification_accepts_legacy_zero_and_rejects_mismatch():
    from fx.backtest.costs import cost_mismatch

    assert cost_mismatch({"cost_model": "data", "spread_pips": None, "slippage_pips": 0.0},
                         {"cost": "data", "spread": None, "slippage": 0.0}) is None
    request = {"cost": "data", "spread": None, "slippage": 0.0,
               "commission_usd_per_lot": 7.25, "trade_through_pips": 0.4}
    assert cost_mismatch({"cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
                          "commission_usd_per_lot": 7.25, "trade_through_pips": 0.4}, request) is None
    assert cost_mismatch({"cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
                          "commission_usd_per_lot": 8.0, "trade_through_pips": 0.4}, request) == \
        "commission_usd_per_lot: expected 7.25, got 8.0"
    assert cost_mismatch({"cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
                          "commission_usd_per_lot": True,
                          "trade_through_pips": 0.4}, request) == \
        "commission_usd_per_lot: invalid expected or recorded value"
    full = {"cost_model": "fixed", "spread_pips": 1.2, "slippage_pips": 0.3,
            "commission_usd_per_lot": 0.0, "trade_through_pips": 0.0}
    requested = {"cost": "fixed", "spread": 1.2, "slippage": 0.3}
    assert cost_mismatch(full, requested) is None
    for key, bad in (("spread_pips", 1.3), ("slippage_pips", 0.4), ("cost_model", "data")):
        mismatch = cost_mismatch({**full, key: bad}, requested)
        assert mismatch is not None and key in mismatch
    assert cost_mismatch({"cost_model": "fixed", "spread_pips": 1.2,
                          "slippage_pips": 0.3, "commission_usd_per_lot": 2.0}, requested) == \
        "commission_usd_per_lot: expected 0.0, got 2.0"
    full_without_new = {k: v for k, v in full.items()
                        if k not in ("commission_usd_per_lot", "trade_through_pips")}
    assert cost_mismatch(full_without_new, requested) is None
    for key, value in (("commission_usd_per_lot", 0.1), ("trade_through_pips", 0.1)):
        assert cost_mismatch(full_without_new, {**requested, key: value}) is not None
    for key in ("cost_model", "spread_pips", "slippage_pips"):
        assert cost_mismatch({k: v for k, v in full.items() if k != key}, requested) is not None


@pytest.mark.parametrize(("source", "mismatch_field", "missing", "requested_new_cost"), [
    (source, field, missing, None)
    for source in ("cached", "local")
    for field in ("cost_model", "spread_pips", "slippage_pips")
    for missing in (True, False)
] + [
    (source, None, True, requested)
    for source in ("cached", "local")
    for requested in (None, "commission_usd_per_lot", "trade_through_pips")
])
def test_optimizer_rejects_cost_mismatch_on_cached_and_local_results(
        tmp_path, monkeypatch, source, mismatch_field, missing, requested_new_cost):
    from fx.backtest.costs import cost_mismatch
    from fx.web import optimize_manager, optimize_remote
    from screen_util import make_strategy

    batch_id = "123456abcdef"
    tag = f"opt-{batch_id}-01"
    strategy_root = tmp_path / "queue" / batch_id / "strategies"
    make_strategy(strategy_root, "cost_probe")
    app = App(tmp_path / "runs", tmp_path / "data", SYNTH_TUNE, config.symbols(), {},
              strategies_dir=strategy_root)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    queue._ensure_thread = lambda: None
    request = {"strategy": "cost_probe", "symbol": "EURUSD", "tf": "H1",
               "start": "2024-01-07", "end": "2024-01-09", "params": {},
               "cost": "data", "spread": None, "slippage": 0.0,
               "sizing": "fixed", "size": 0.1, "balance": 10000.0,
               "warmup_days": 0, "commission_usd_per_lot": 0.0, "trade_through_pips": 0.0}
    if requested_new_cost:
        request[requested_new_cost] = 0.4
    request_params = {"cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
                      "initial_balance": 10000.0, "sizing": "fixed", "risk_pct": None, "lots": 0.1,
                      "commission_usd_per_lot": request["commission_usd_per_lot"],
                      "trade_through_pips": request["trade_through_pips"]}
    batch = {"id": batch_id, "strategy": "cost_probe", "worker": None, "status": "queued",
             "basis": "usd", "cases": [{"id": "01", "status": "queued", "message": "",
                                           "request": request, "baseline": False}]}
    (queue.root / batch_id).mkdir(parents=True)
    queue._write(batch)
    monkeypatch.setattr(optimize_manager, "freeze_status", lambda _: {"status": "frozen"})

    def write_result(run_id, params):
        run_dir = app.runs_dir / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "params.json").write_text(json.dumps(params), encoding="utf-8")
        (run_dir / "summary.json").write_text(json.dumps({"n_trades": 0}), encoding="utf-8")

    try:
        # Simulate a legacy artifact without either newer cost field, then alter
        # an existing required field when this case exercises a mismatch.
        artifact_params = {k: v for k, v in request_params.items()
                           if k not in ("commission_usd_per_lot", "trade_through_pips")}
        if missing and mismatch_field is not None:
            artifact_params.pop(mismatch_field, None)
        elif mismatch_field == "cost_model":
            artifact_params[mismatch_field] = "fixed"
        elif mismatch_field == "spread_pips":
            artifact_params[mismatch_field] = 1.2
        elif mismatch_field == "slippage_pips":
            artifact_params[mismatch_field] = 0.3

        if source == "cached":
            cached_id = f"20261126-cost_probe-EURUSD-H1_{tag}"
            write_result(cached_id, artifact_params)
            reruns = []
            fresh_id = f"20261126-cost_probe-EURUSD-H1_{tag}-fresh"

            def remote(_host, req, _root, run_app, remote_tag, *, cancel_event=None):
                reruns.append(remote_tag)
                assert remote_tag == tag
                assert cost_mismatch(request_params, req) is None
                write_result(fresh_id, request_params)
                return fresh_id

            monkeypatch.setattr(optimize_remote, "run_remote", remote)
            batch["worker"] = "test-worker"
            monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"test-worker": object()})
            monkeypatch.setattr(optimize_manager, "probe", lambda *_a, **_k: {"status": "worker_ready"})
            queue._run_batch(batch)
            result = queue.get("cost_probe", batch_id)["cases"][0]
            if mismatch_field is None:
                if requested_new_cost is None:
                    assert reruns == []
                    assert result["status"] == "done" and result["run_id"] == cached_id
                else:
                    assert reruns == [tag]
                    assert result["status"] == "done" and result["run_id"] == fresh_id
                    assert requested_new_cost in result["message"]
                return
            assert reruns == [tag]
            assert result["status"] == "done" and result["run_id"] == fresh_id
            assert mismatch_field in result["message"]
        else:
            local_id = f"20261126-cost_probe-EURUSD-H1_{tag}-local"
            write_result(local_id, artifact_params)
            monkeypatch.setattr(jobs, "submit_validated", lambda *_a, **_k: {"id": "deadbeef"})
            monkeypatch.setattr(jobs, "get", lambda _: {"status": "done", "run_id": local_id})
            queue._run_batch(batch)
            result = queue.get("cost_probe", batch_id)["cases"][0]
            if mismatch_field is None:
                if requested_new_cost is None:
                    assert result["status"] == "done" and result["run_id"] == local_id
                else:
                    assert result["status"] == "failed" and result.get("run_id") is None
                    assert requested_new_cost in result["message"]
                return
            assert result["status"] == "failed" and result.get("run_id") is None
            assert mismatch_field in result["message"]
    finally:
        queue.close()
        jobs.shutdown()


@pytest.mark.parametrize("reported_trade_through", [0.4, 0.5])
def test_optimize_worker_compute_passes_captured_costs_to_cli(tmp_path, monkeypatch, reported_trade_through,
                                                              m1_factory):
    import json
    import os
    import sys
    import zipfile

    from fx import cli
    from fx.data import config as data_config, store
    from fx.web import market_cache, market_prewarm
    from fx.web.optimize_worker import _execute_compute
    import shutil
    import threading
    import pandas as pd

    root = tmp_path / "station" / "jobs" / "stage"
    root.mkdir(parents=True)
    manifest_path = root / "manifest.json"
    request = {"strategy": "synthetic", "symbol": "EURUSD", "tf": "H1",
               "start": "2024-01-02", "end": "2024-01-03", "params": {},
               "cost": "data", "spread": None, "slippage": 0.0,
               "sizing": "fixed", "size": 0.1,
               "balance": 10000.0, "warmup_days": 283,
               "commission_usd_per_lot": 7.25, "trade_through_pips": 0.4}
    segments = {"tune": ["2024-01-01", "2024-01-03"], "validate": ["2024-01-03", "2024-01-04"],
                "holdout": ["2024-01-04", None]}
    start, end = pd.Timestamp(request["start"], tz="UTC"), pd.Timestamp(request["end"], tz="UTC")
    warm = start - pd.Timedelta(days=request["warmup_days"])
    minute = pd.Timedelta(minutes=1)
    source = tmp_path / "local"
    directory = store.m1_dir(source, "EURUSD")
    directory.mkdir(parents=True)
    rows = m1_factory([warm - minute, warm, start, end - minute, end, end + pd.Timedelta(days=1)])
    for year, frame in rows.groupby(rows.time.dt.year):
        frame.to_parquet(directory / f"{year}.parquet", index=False)
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    policy = market_cache.MarketWindows.from_segments(segments, 30)
    required = policy.assigned(source, "EURUSD", warm, end, threading.Event())
    cache = root.parent.parent / "cache"
    cache.mkdir()
    prewarmed, _ = market_prewarm._objects(source, ["EURUSD"], policy, threading.Event())
    for item in prewarmed:
        shutil.copyfile(item.path, cache / f"{item.sha256}.parquet")
        assert (pd.read_parquet(item.path).time < end + pd.Timedelta(days=1)).all()
    manifest_path.write_text(json.dumps({"tag": "opt-worker", "request": request,
                                         "data_files": [item.manifest_item() for item in required]}), encoding="utf-8")
    with zipfile.ZipFile(root / "input.zip", "w") as archive:
        archive.writestr("config/settings.yaml", "segments: {}\n")
        archive.writestr("config/symbols.yaml", "{}\n")
    monkeypatch.setattr(data_config, "settings", lambda: {"segments": segments})
    monkeypatch.setattr(sys, "path", list(sys.path))
    for key in ("FX_DATA_DIR", "FX_RUNS_DIR", "FX_STRATEGIES_DIR"):
        monkeypatch.setenv(key, str(tmp_path / f"original-{key}"))
    seen = {}

    def fake_backtest(args):
        assert args.warmup_days == 283
        actual = store.read_m1(os.environ["FX_DATA_DIR"], args.symbol)
        pd.testing.assert_frame_equal(actual, rows[rows.time.between(warm, end - minute)].reset_index(drop=True))
        seen.update(commission=args.commission, trade_through=args.trade_through,
                    use_spread_floor=args.use_spread_floor)
        run_dir = Path(os.environ["FX_RUNS_DIR"]) / "worker-run"
        run_dir.mkdir(parents=True)
        params = {"cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
                  "initial_balance": 10000.0, "sizing": "fixed", "risk_pct": None, "lots": 0.1,
                  "commission_usd_per_lot": args.commission,
                  "trade_through_pips": reported_trade_through}
        (run_dir / "params.json").write_text(json.dumps(params), encoding="utf-8")
        (run_dir / "summary.json").write_text('{"n_trades": 0}', encoding="utf-8")

    from pathlib import Path
    monkeypatch.setattr(cli, "cmd_backtest", fake_backtest)
    if reported_trade_through == 0.4:
        result = _execute_compute(manifest_path)
        assert seen == {"commission": 7.25, "trade_through": 0.4, "use_spread_floor": False}
        assert result == {"run_id": "worker-run"}
        with zipfile.ZipFile(root / "result.zip") as archive:
            assert "worker-run/params.json" in archive.namelist()
            assert "worker-run/summary.json" in archive.namelist()
    else:
        with pytest.raises(RuntimeError, match="trade_through_pips: expected 0.4, got 0.5"):
            _execute_compute(manifest_path)
        assert seen == {"commission": 7.25, "trade_through": 0.4, "use_spread_floor": False}
        assert not (root / "result.zip").exists()


def test_switch_survives_strategy_lint_verify_and_optimizer(tmp_path):
    from fx.screen.core import load_target, neighbors
    from fx.stratgen.freeze import freeze

    strategy = copy_demo(tmp_path / "strategies")
    edit(strategy, "- **E1**〔AI補完〕上穿：", "- **E1**〔AI補完〕`enabled` 開啟時才判斷上穿：")
    edit(strategy, "| fast |", "| enabled | true | false–true | 啟用上穿 | 〔AI補完〕 |\n| fast |")
    edit(strategy, "## AI 補完記錄\n", "## AI 補完記錄\n\n- **參數 enabled**（2026-11-10）預設開啟入場。\n")
    edit(strategy, 'DEFAULTS = {', 'TUNING_TIMEFRAMES = ("M15", "H1")\nDEFAULTS = {"enabled": True, ', "strategy.py")
    edit(strategy, "        for name, (lo, hi) in RANGES.items():",
         '        if not isinstance(p["enabled"], bool):\n            raise ValueError("enabled 必須是布林值")\n'
         '        for name, (lo, hi) in RANGES.items():', "strategy.py")
    edit(strategy, '    def on_bar(self, ctx):\n',
         '    def on_bar(self, ctx):\n        if not self.params["enabled"]:\n            return None\n', "strategy.py")
    assert not lint(strategy).errors
    m1 = random_walk_m1(start="2024-03-01", days=5, seed=21)
    result = verify(strategy, "2024-03-04", "2024-03-06", m1=m1, segments=SYNTH_TUNE,
                    spec=config.symbol("EURUSD"), progress=lambda *_: None)
    assert result["passed"]
    freeze(strategy)
    target = load_target(strategy)
    assert any(n["param"] == "enabled" and n["value"] is False for n in neighbors(target.params, 0.1)[0])
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SYNTH_TUNE,
              symbols=config.symbols(), registry={}, strategies_dir=strategy.parent)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    try:
        schema = queue.describe(strategy.name)
        assert schema["timeframes"] == ["M15", "H1"]
        assert next(p for p in schema["params"] if p["name"] == "enabled")["choices"] == [False, True]
    finally:
        queue.close()
        jobs.shutdown()


def test_optimizer_shutdown_requeues_interrupted_cases_and_preserves_results(tmp_path):
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=SYNTH_TUNE,
              symbols=config.symbols(), registry={})
    app.runs_dir.mkdir(parents=True)
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    batch_id = "a" * 12
    batch_dir = queue.root / batch_id
    batch_dir.mkdir(parents=True)
    batch = {"id": batch_id, "strategy": "demo", "worker": None, "status": "running",
             "message": "", "cases": [
                 {"id": "01", "status": "running", "message": ""},
                 {"id": "02", "status": "done", "message": "kept", "run_id": "existing"},
                 {"id": "03", "status": "failed", "message": "historic failure"}]}
    queue._write(batch)
    canceled = threading.Event()

    def active_remote():
        assert queue.stop.wait(2)
        time.sleep(0.05)
        canceled.set()

    active = threading.Thread(target=active_remote)
    active.start()
    queue.batch_threads.add(active)
    try:
        queue.close()
        assert canceled.is_set() and not active.is_alive()
        saved = json.loads((batch_dir / "batch.json").read_text(encoding="utf-8"))
        assert saved["status"] == "queued"
        assert saved["cases"][0]["status"] == "queued"
        assert "已停止" in saved["cases"][0]["message"]
        assert saved["cases"][1]["status"] == "done"
        assert saved["cases"][2]["status"] == "failed"
    finally:
        jobs.shutdown()


def _isolated_optimizer(root, calls, release):
    """Use the normal executors up to the local launch/remote transport boundary."""
    from unittest.mock import patch
    from fx.web import optimize_manager, optimize_remote

    app = App(root / "runs", root / "data", SYNTH_TUNE, config.symbols(), {}, strategies_dir=root / "strategies")
    def launch(tag):
        calls.put(tag)
        release.wait(15)
        raise RuntimeError("isolated worker stopped")

    jobs = SimpleNamespace(app=app, _find_run=lambda *_: None, submit_validated=lambda _, *, tag, **kw: launch(tag))
    manager = Optimizer(jobs)
    host = SimpleNamespace(enabled=True)
    with (patch.object(optimize_manager, "load_hosts", return_value={"test-win": host}),
          patch.object(optimize_manager, "probe", return_value={"status": "worker_ready"}),
          patch.object(optimize_remote, "run_remote", side_effect=lambda h, r, s, a, tag, **kw: launch(tag))):
        manager.start()
        manager.thread.join()


def test_dispatcher_overlap_and_crash_takeover_preserve_worker_parallelism(tmp_path, monkeypatch):
    from screen_util import make_strategy
    from fx.web import optimize_manager

    strategy = make_strategy(tmp_path / "strategies", "takeover")
    app = App(tmp_path / "runs", tmp_path / "data", SYNTH_TUNE, config.symbols(), {}, strategies_dir=strategy.parent)
    inspect_queue = Optimizer(SimpleNamespace(app=app))
    monkeypatch.setattr(inspect_queue, "_ensure_thread", lambda: None)
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"test-win": SimpleNamespace(enabled=True)})
    body = {"start": "2024-01-01", "end": "2025-01-01", "values": {"entry_hour": [7, 8]}}
    batches = [inspect_queue.submit(strategy.name, {**body, "worker": worker}) for worker in (None, "test-win")]
    for batch in list(inspect_queue._batches()):
        batch["cases"][0].update(status="done", message="historical baseline")
        inspect_queue._write(batch)
    expected = {f"opt-{b['id']}-02" for b in batches}
    ctx = multiprocessing.get_context("spawn")
    calls, release = ctx.Queue(), ctx.Event()
    first, replacement = [ctx.Process(target=_isolated_optimizer, args=(tmp_path, calls, release)) for _ in range(2)]
    try:
        first.start()
        assert {calls.get(timeout=8) for _ in batches} == expected
        replacement.start()
        inspect_queue.close()
        assert all(b["status"] == "running" for b in inspect_queue._batches())
        with pytest.raises(queues.Empty):
            calls.get(timeout=1.5)
        first.kill()
        first.join(5)
        assert not first.is_alive()
        assert {calls.get(timeout=8) for _ in batches} == expected
        assert all(b["cases"][0]["message"] == "historical baseline" for b in inspect_queue._batches())
    finally:
        for process in (first, replacement):
            if process.is_alive():
                process.kill()
                process.join(5)
        calls.close()


def test_queue_resumes_on_assigned_worker_without_local_fallback(tmp_path, monkeypatch):
    from fx.web import optimize_manager, optimize_remote

    strategy = copy_demo(tmp_path / "strategies")
    sheet_hash, code_hash = current_hashes(strategy)
    frozen = {"version": 1, "sheet_sha256": sheet_hash, "code_sha256": code_hash}
    (strategy / "凍結.json").write_text(json.dumps({"current": frozen}), encoding="utf-8")
    st = config.settings()
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=st["segments"],
              symbols=config.symbols(), registry={}, strategies_dir=strategy.parent)
    jobs = JobManager(app)
    host = SimpleNamespace(enabled=True)
    online = False
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"windows-test": host})
    monkeypatch.setattr(optimize_manager, "probe", lambda _, **_k: {"status": "worker_ready" if online else "offline"})
    calls = []
    disconnected = False

    def remote(worker, request, root, run_app, tag, *, cancel_event=None):
        nonlocal online, disconnected
        assert worker is host
        assert run_app is app
        assert current_hashes(root / strategy.name) == (sheet_hash, code_hash)
        assert request["start"] == "2019-01-07"
        calls.append(request["params"]["fast"])
        if request["params"]["fast"] == 11 and not disconnected:
            online = False
            disconnected = True
            raise OSError("connection lost")
        out = app.runs_dir / tag
        out.mkdir()
        (out / "params.json").write_text(json.dumps({
            "cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
            "initial_balance": 10000.0, "sizing": "risk", "risk_pct": 1.0, "lots": None,
        }))
        (out / "summary.json").write_text('{"n_trades":0}')
        return tag

    monkeypatch.setattr(optimize_remote, "run_remote", remote)
    queue = Optimizer(jobs)
    body = {"start": "2019-01-07", "end": "2019-01-09", "worker": "windows-test",
            "values": {"fast": [11]}}
    try:
        with pytest.raises(ApiError, match="只使用調參段"):
            queue.submit(strategy.name, {**body, "end": "2022-01-01"})
        batch = queue.submit(strategy.name, body)
        deadline = time.monotonic() + 5
        while not queue.get(strategy.name, batch["id"])["message"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert queue.get(strategy.name, batch["id"])["status"] == "queued"
        assert not calls and not jobs.list()
        queue.close()
        queue.thread.join(2)
        online = True
        queue = Optimizer(jobs)
        queue.start()
        deadline = time.monotonic() + 5
        while not disconnected and time.monotonic() < deadline:
            time.sleep(0.01)
        while queue.get(strategy.name, batch["id"])["cases"][1]["status"] != "queued" and time.monotonic() < deadline:
            time.sleep(0.01)
        result = queue.get(strategy.name, batch["id"])
        assert result["status"] == "queued"
        assert [case["status"] for case in result["cases"]] == ["done", "queued"]
        online = True
        queue.wake.set()
        while queue.get(strategy.name, batch["id"])["status"] != "done" and time.monotonic() < deadline:
            time.sleep(0.01)
        result = queue.get(strategy.name, batch["id"])
        assert calls == [10, 11, 11]
        assert result["status"] == "done"
        assert result["completed"] == 2
        assert all(case["summary"]["n_trades"] == 0 for case in result["cases"])
        assert not jobs.list()
    finally:
        queue.close()
        jobs.shutdown()


@pytest.mark.parametrize("tag", ["has_underscore", "x" * 33])
def test_remote_optimize_rejects_tags_outside_cli_format_before_ssh(tmp_path, monkeypatch, tag):
    from fx.shadow.hosts import Host
    from fx.web import optimize_remote

    host = Host(id="test-worker", host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")
    monkeypatch.setattr(optimize_remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(optimize_remote, "_ps", lambda *args, **kwargs: pytest.fail("SSH must not run"))

    with pytest.raises(ValueError, match="工作標記格式"):
        optimize_remote.run_remote(host, {}, tmp_path, SimpleNamespace(symbols={}), tag)


def test_remote_cancel_is_bounded_and_checks_process_identity(tmp_path, monkeypatch):
    from fx.shadow.hosts import Host
    from fx.web import optimize_remote

    host = Host(id="test-worker", host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")
    seen = {}
    monkeypatch.setattr(optimize_remote, "_ps", lambda h, script, **kw: (
        seen.update(script=script, kwargs=kw) or SimpleNamespace(returncode=0)))
    assert optimize_remote._cancel_remote(host, "jobs/case-1", "C:\\fx\\jobs\\case-1\\manifest.json",
                                           "C:\\fx\\runtime\\python.exe")
    assert seen["kwargs"]["timeout"] == 12
    assert "Get-CimInstance Win32_Process" in seen["script"]
    assert "$gp.Path" in seen["script"] and "CommandLine" in seen["script"]
    assert "Stop-Process -Id" in seen["script"]
    assert "creation_filetime" in seen["script"] and "TryParse" in seen["script"]
    assert "Start-Sleep -Milliseconds 250" in seen["script"]
    assert "exit 5" in seen["script"]


def test_remote_cancelled_upload_stops_local_transport_without_uncertain_record(tmp_path, monkeypatch):
    import subprocess
    import threading
    from fx.web import optimize_remote

    event = threading.Event()
    created = []

    class Proc:
        returncode = -15
        def __init__(self):
            self.calls = 0
            self.terminated = False
        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                event.set()
                raise subprocess.TimeoutExpired("scp", timeout)
            return "", ""
        def terminate(self):
            self.terminated = True

    proc = Proc()
    monkeypatch.setattr(optimize_remote.subprocess, "Popen", lambda *a, **kw: (created.append(proc) or proc))
    from fx.shadow.hosts import Host
    host = Host(id="test-worker", host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")
    monkeypatch.setattr(Host, "upload_command", lambda *a: ["scp"])
    with pytest.raises(RuntimeError, match="本地傳輸已停止"):
        optimize_remote._upload(host, tmp_path / "input.zip", "remote/path", 30, cancel_event=event)
    assert created == [proc] and proc.terminated


def test_cancelled_remote_operation_before_launch_does_not_spawn(tmp_path, monkeypatch):
    import threading
    from fx.web import optimize_remote

    event = threading.Event()
    event.set()
    monkeypatch.setattr(optimize_remote.subprocess, "Popen", lambda *a, **kw: pytest.fail("must not spawn"))
    with pytest.raises(RuntimeError, match="尚未啟動"):
        optimize_remote._communicate_cancelable(["ssh"], timeout=10, cancel_event=event)


def test_remote_deadline_runs_identity_checked_cancel_and_is_classified(tmp_path, monkeypatch):
    import threading
    from fx.web import optimize_remote

    event = threading.Event()
    checks = []

    class Proc:
        returncode = -9
        def communicate(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired("ssh", timeout)
            return "", ""
        def kill(self):
            checks.append("killed-local-transport")

    moments = iter((0.0, 2.0))
    monkeypatch.setattr(optimize_remote.subprocess, "Popen", lambda *a, **k: Proc())
    monkeypatch.setattr(optimize_remote.time, "monotonic", lambda: next(moments))

    def cancel():
        checks.append("identity-checked-cancel")
        return False

    with pytest.raises(optimize_remote.RemoteSSHTimeout, match="停止未確認"):
        optimize_remote._communicate_cancelable(["ssh"], timeout=1, cancel_event=event,
                                                on_cancel=cancel, label="run")
    assert checks == ["identity-checked-cancel", "killed-local-transport"]


@pytest.mark.parametrize(("bad_telemetry", "cleanup_failure", "calibration_failure", "approval_flow", "cost_mismatch"), [
    (False, "none", False, False, False), (True, "none", False, False, False),
    (False, "timeout", False, False, False), (True, "timeout", False, False, False),
    (False, "only", False, False, False), (True, "only", False, False, False),
    (False, "none", True, False, False), (True, "none", True, False, False),
    (False, "timeout", True, False, False), (True, "timeout", True, False, False),
    (False, "only", True, False, False), (True, "only", True, False, False),
    (False, "none", False, True, False), (False, "none", False, False, "commission"),
    (False, "none", False, False, "spread"), (False, "none", False, False, "slippage"),
    (False, "none", False, False, "missing_new_zero"),
    (False, "none", False, False, "missing_new_commission"),
    (False, "none", False, False, "missing_new_through"),
    (False, "none", False, False, "missing_model"),
    (False, "none", False, False, "missing_spread"),
    (False, "none", False, False, "missing_slippage"),
    (False, "none", False, False, "missing_lots"),
])
def test_optimize_remote_uses_exact_workload_timeout_and_verified_worker_context(
        tmp_path, monkeypatch, bad_telemetry, cleanup_failure, calibration_failure, approval_flow, cost_mismatch):
    import hashlib
    import subprocess
    import threading
    import zipfile
    from pathlib import Path
    from types import SimpleNamespace

    from fx import remote_timeout
    from fx.shadow.hosts import Host
    from fx.web import market_cache, optimize_remote
    from screen_util import freeze_now, make_strategy
    from stratgen_util import SYNTH_TUNE

    if calibration_failure:
        monkeypatch.setattr(remote_timeout, "fingerprint",
                            lambda *_a, **_k: (_ for _ in ()).throw(OSError("fingerprint failure")))

    strategy_root = tmp_path / "strategies"
    strategy = make_strategy(strategy_root, "opt_probe")
    freeze_now(strategy)
    freeze = json.loads((strategy / "凍結.json").read_text())["current"]
    request = {"strategy": "opt_probe", "symbol": "EURUSD", "tf": "H1",
               "start": "2024-02-01T00:00:00+00:00", "end": "2024-02-02T00:00:00+00:00",
               "params": {}, "cost": "fixed", "spread": 1.0, "slippage": 0.0,
               "sizing": "risk", "size": 1.0, "balance": 10000.0, "warmup_days": 0}
    if cost_mismatch == "commission":
        request.update(commission_usd_per_lot=7.25, trade_through_pips=0.4)
    elif cost_mismatch == "missing_new_zero":
        request.update(commission_usd_per_lot=0.0, trade_through_pips=0.0)
    elif cost_mismatch == "missing_new_commission":
        request.update(commission_usd_per_lot=7.25, trade_through_pips=0.0)
    elif cost_mismatch == "missing_new_through":
        request.update(commission_usd_per_lot=0.0, trade_through_pips=0.4)
    elif cost_mismatch in ("missing_model", "missing_spread", "missing_slippage"):
        request.update(cost="data", spread=None, slippage=0.0)
    app = SimpleNamespace(symbols={"EURUSD": config.symbol("EURUSD")}, segments=SYNTH_TUNE,
                          data_dir=tmp_path / "data", runs_dir=tmp_path / "runs")
    app.data_dir.mkdir()
    host = Host(id="test-worker", host="worker.example", user="fxworker",
                identity_file=tmp_path / "id", known_hosts_file=tmp_path / "known")
    object_file = tmp_path / "EURUSD-2024.parquet"
    object_file.write_bytes(b"synthetic")
    from fx.web.market_cache import MarketObject
    market_object = MarketObject("EURUSD", 2024, object_file, object_file.stat().st_size,
                                 hashlib.sha256(b"synthetic").hexdigest(), "b" * 64)
    context = {"python": "3.12.1", "implementation": "CPython", "platform": "Windows-11",
               "runtime_sha256": "a" * 64, "executable": "C:/worker/runtime/python.exe",
               "package_versions": {"numpy": "2.0", "pandas": "2.2", "pyarrow": "18.0", "PyYAML": "6.0"},
               "data_path": "D:/fx/data", "cache_path": "D:/fx/cache",
               "resource_policy": {"enabled": True, "cpu_percent": 5, "memory_mib": 1024,
                                   "process_memory_mib": 2048}, "resource_applied": True}
    monkeypatch.setattr(optimize_remote, "load_hosts", lambda _: {host.id: host})
    monkeypatch.setattr(market_cache, "market_objects", lambda *a, **k: [market_object])
    monkeypatch.setattr(market_cache, "begin_use", lambda *a, **k: True)
    monkeypatch.setattr(market_cache, "end_use", lambda *a, **k: None)
    monkeypatch.setattr(market_cache, "prepare_workspace", lambda *a, **k: None)
    monkeypatch.setattr(market_cache, "stage_objects", lambda *a, **k: None)
    uploaded_settings = []
    def record_upload(_host, path, *_args, **_kwargs):
        if cost_mismatch and Path(path).name == "input.zip":
            with zipfile.ZipFile(path) as zf:
                uploaded_settings.append(__import__("yaml").safe_load(zf.read("config/settings.yaml")))
    monkeypatch.setattr(optimize_remote, "_upload", record_upload)
    monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *a, **k: None)
    monkeypatch.setattr(optimize_remote, "_worker_context", lambda *a, **k: context)
    monkeypatch.setattr(optimize_remote, "_record_cancel_uncertain", lambda *a, **k: None)
    monkeypatch.setattr(optimize_remote, "_clear_cancel_uncertain", lambda *a, **k: None)

    run_id = "20261116-opt_probe-EURUSD-H1_opt-timeout"
    freeze_record = {"version": freeze["version"], "sheet_sha256": freeze["sheet_sha256"],
                     "code_sha256": freeze["code_sha256"]}
    artifact = tmp_path / "fake-result.zip"
    active = {"tag": "opt-timeout", "run_id": run_id, "fail": False}

    def build_artifact(tag):
        active["tag"] = tag
        active["run_id"] = f"20261116-opt_probe-EURUSD-H1_{tag}"
        params = {"run_id": active["run_id"], "strategy_key": "opt_probe", "symbol": "EURUSD", "timeframe": "H1",
                  "start": request["start"], "end": request["end"], "tag": tag, "segment": None,
                  "strategy_params": {"entry_hour": 8, "stop_pips": 20.0, "hold": 1},
                  "cost_model": "fixed", "spread_pips": 1.0, "slippage_pips": 0.0,
                  "initial_balance": 10000.0, "sizing": "risk", "risk_pct": 1.0, "lots": None,
                  "strategy_freeze": freeze_record,
                  "load_seconds": (None if bad_telemetry else 1.0), "run_seconds": 2.0}
        if cost_mismatch in ("missing_model", "missing_spread", "missing_slippage"):
            params.update(cost_model="data", spread_pips=None, slippage_pips=0.0)
        if cost_mismatch == "missing_lots":
            params.pop("lots", None)
        if cost_mismatch:
            if cost_mismatch == "commission":
                params["commission_usd_per_lot"] = 8.0
                params["trade_through_pips"] = 0.4
            elif cost_mismatch == "spread":
                params["spread_pips"] = 0.5
            elif cost_mismatch == "slippage":
                params["slippage_pips"] = 0.5
            elif cost_mismatch.startswith("missing_new_"):
                params.pop("commission_usd_per_lot", None)
                params.pop("trade_through_pips", None)
            elif cost_mismatch in ("missing_model", "missing_spread", "missing_slippage"):
                params.pop({"missing_model": "cost_model", "missing_spread": "spread_pips",
                            "missing_slippage": "slippage_pips"}[cost_mismatch], None)
        with zipfile.ZipFile(artifact, "w") as archive:
            archive.writestr(f"{active['run_id']}/params.json", json.dumps(params))
            archive.writestr(f"{active['run_id']}/summary.json", json.dumps({"n_decisions": ("unknown" if bad_telemetry else 100)}))
            archive.writestr(f"{active['run_id']}/trades.json", "[]")
            archive.writestr(f"{active['run_id']}/rejects.json", "[]")

    build_artifact("opt-timeout")
    observed_timeouts = []

    def powershell(_host, _script, **options):
        observed_timeouts.append(options["timeout"])
        if active["fail"]:
            raise optimize_remote.RemoteSSHTimeout("seed timeout")
        payload = {"ok": True, "run_id": active["run_id"], "worker_context": context}
        return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

    download_attempts = 0
    def download(argv, **_kwargs):
        nonlocal download_attempts
        download_attempts += 1
        if download_attempts == 1:
            Path(argv[-1]).write_bytes(b"partial")
            return subprocess.CompletedProcess(argv, 255, "", "Connection closed by worker")
        import shutil
        shutil.copyfile(artifact, argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(optimize_remote, "_ps", powershell)
    monkeypatch.setattr(type(host), "reset_master", lambda _self: None)
    if cleanup_failure == "timeout":
        monkeypatch.setattr(optimize_remote, "_ps", lambda *a, **k:
                            (_ for _ in ()).throw(optimize_remote.RemoteSSHTimeout("compute deadline")))
    if cleanup_failure in ("timeout", "only"):
        monkeypatch.setattr(optimize_remote, "_remove_workspace", lambda *a, **k:
                            (_ for _ in ()).throw(OSError("cleanup unavailable")))
    monkeypatch.setattr(optimize_remote, "_communicate_cancelable", download)
    monkeypatch.setattr(optimize_remote, "run_multiplexed",
                        lambda _h, build, once, **kw: once(build(False)))
    original_estimate = remote_timeout.estimated_decisions
    seeded = set()

    def seed_baseline(path, identity, workload):
        if identity and workload and (identity, workload) not in seeded:
            seeded.add((identity, workload))
            for i in range(3):
                d = {"timeout_seconds": 3600, "reason": "seed", "capped": False,
                     "identity_match": True}
                remote_timeout.append_row(path, remote_timeout.make_row(
                    run_id=f"opt-baseline-{i}", identity=identity, workload=workload, decision=d,
                    status="success", stage="complete", n_decisions=100,
                    compute_seconds=2000, launch_seconds=30))
        return original_estimate(path, identity, workload)

    monkeypatch.setattr(remote_timeout, "estimated_decisions",
                        original_estimate if approval_flow else seed_baseline)
    if approval_flow:
        # First invocation supplies an actual failed telemetry source. The approval is
        # issued against that source, then consumed by a distinct invocation tag.
        active["fail"] = True
        with pytest.raises(optimize_remote.RemoteSSHTimeout, match="seed timeout"):
            optimize_remote.run_remote(host, request, strategy_root, app, "opt-source",
                                       cancel_event=threading.Event())
        from fx import remote_timeout_approval
        remote_timeout_approval.approve(tmp_path, run_id="opt-source", timeout_seconds=14400,
                                        reason="optimize dispatch regression")
        active["fail"] = False
        for tag, expected_timeout in (("opt-approved", 14400), ("opt-next", 3600)):
            build_artifact(tag)
            result = optimize_remote.run_remote(host, request, strategy_root, app, tag,
                                                cancel_event=threading.Event())
            assert result == active["run_id"]
            assert observed_timeouts[-1] == expected_timeout
        rows = remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
        approved_row, = [row for row in rows if row.get("run_id") == "opt-approved"]
        assert approved_row["reason"] == "approved_once"
        assert approved_row["timeout_seconds"] == 14400 and approved_row["approval_id"]
        assert next(row for row in rows if row.get("run_id") == "opt-next")["timeout_seconds"] == 3600
        return
    if cleanup_failure == "timeout":
        with pytest.raises(optimize_remote.RemoteSSHTimeout, match="compute deadline"):
            optimize_remote.run_remote(host, request, strategy_root, app, "opt-timeout",
                                       cancel_event=threading.Event())
        row, = [item for item in remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
                if item.get("run_id") == "opt-timeout"]
        assert row["status"] == "ssh_timeout" and row["stage"] == "worker"
        assert row["cleanup_failed"] is True
        return
    if cleanup_failure == "only":
        with pytest.raises(OSError, match="cleanup unavailable"):
            optimize_remote.run_remote(host, request, strategy_root, app, "opt-timeout",
                                       cancel_event=threading.Event())
        row, = [item for item in remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
                if item.get("run_id") == "opt-timeout"]
        assert row["status"] == "failed" and row["stage"] == "cleanup"
        assert row["cleanup_failed"] is False
        return
    if cost_mismatch and cost_mismatch != "missing_new_zero":
        with pytest.raises(ValueError, match="回測產物成本不符"):
            optimize_remote.run_remote(host, request, strategy_root, app, "opt-timeout",
                                       cancel_event=threading.Event())
        if cost_mismatch == "commission":
            assert uploaded_settings[0]["backtest"]["commission_usd_per_lot"] == 7.25
            assert uploaded_settings[0]["backtest"]["trade_through_pips"] == 0.4
        return
    result = optimize_remote.run_remote(host, request, strategy_root, app, "opt-timeout",
                                        cancel_event=threading.Event())
    assert result == run_id
    assert observed_timeouts == ([3600] if calibration_failure else [4150])
    records = remote_timeout.read_rows(tmp_path / "remote-timeouts.jsonl")
    run = next(row for row in records if row["run_id"] == "opt-timeout")
    assert run["status"] == "success" and run["identity_match"] is (not calibration_failure)
    assert run["details"]["result_download_attempts"] == 2
    if calibration_failure:
        assert run["identity"] is None and run["workload"] is None
    if bad_telemetry:
        assert run["n_decisions"] is None and run["compute_seconds"] is None
    else:
        assert run["n_decisions"] == 100 and run["compute_seconds"] == 3.0
    assert run["details"]["strategy_key"] == "opt_probe"
    assert run["details"]["resource_policy"]["cpu_percent"] == 5


def test_clear_cancel_diagnostic_is_noop_when_parent_directory_is_missing(tmp_path, monkeypatch):
    from fx.web import optimize_remote

    monkeypatch.setattr(optimize_remote, "_CANCEL_DIAGNOSTIC", tmp_path / "missing" / "pending.json")
    optimize_remote._clear_cancel_uncertain("tag")
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize(("stdout", "stderr", "reason"), [
    ("", "", "沒有輸出結果"),
    ("", "#< CLIXML\n<Objs><Obj>PowerShell error</Obj></Objs>", "PowerShell 錯誤輸出"),
    ("noise\n[1,2]", "", "不是有效結果"),
])
def test_remote_worker_invalid_output_saves_bounded_private_diagnostic(
        tmp_path, monkeypatch, stdout, stderr, reason):
    import stat
    from types import SimpleNamespace
    from fx.data import config
    from fx.web import optimize_remote

    monkeypatch.setattr(config, "ROOT", tmp_path)
    result = SimpleNamespace(returncode=1, stdout=stdout, stderr=stderr,
                             args=["ssh", "powershell", "-EncodedCommand", "do-not-store-this"])

    with pytest.raises(RuntimeError, match=reason) as caught:
        optimize_remote._worker_payload(result, tag="opt-batch-29", attempt="abc12345", host_id="windows-office")

    diagnostic = tmp_path / ".cache/worker-diagnostics/opt-batch-29-abc12345.txt"
    assert diagnostic.is_file()
    assert diagnostic.stat().st_size <= 25 * 1024
    assert stat.S_IMODE(diagnostic.stat().st_mode) == 0o600
    assert str(diagnostic.relative_to(tmp_path)) in str(caught.value)
    saved = diagnostic.read_text(encoding="utf-8")
    assert "host=windows-office" in saved
    assert "do-not-store-this" not in saved


def test_remote_worker_diagnostic_redacts_secrets_and_encoded_command(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import config
    from fx.web import optimize_remote

    monkeypatch.setattr(config, "ROOT", tmp_path)
    result = SimpleNamespace(returncode=1, stdout="bad output", stderr=(
        'api_key=topsecret {"token":"jsonsecret"} Authorization: Bearer bearersecret '
        '-EncodedCommand abcdef'))

    with pytest.raises(RuntimeError):
        optimize_remote._worker_payload(result, tag="opt-batch-30", attempt="def67890", host_id="windows-office")

    saved = (tmp_path / ".cache/worker-diagnostics/opt-batch-30-def67890.txt").read_text(encoding="utf-8")
    assert all(secret not in saved for secret in ("topsecret", "jsonsecret", "bearersecret", "abcdef"))
    assert saved.count("<redacted>") >= 3


def test_remote_worker_diagnostic_write_failure_preserves_return_code(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import config
    from fx.web import optimize_remote

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(optimize_remote, "_save_worker_diagnostic",
                        lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    result = SimpleNamespace(returncode=17, stdout="", stderr="")

    with pytest.raises(RuntimeError, match=r"返回碼 17.*診斷檔無法寫入"):
        optimize_remote._worker_payload(result, tag="opt-batch-31", attempt="ghi24680")


@pytest.mark.parametrize("timeframe", ["M1", "M5", "H4", "D1"])
def test_disk_backtest_matches_full_engine_across_partition_boundaries(tmp_path, timeframe):
    import pandas as pd

    from fx.backtest import CostModel, Sizing, run_backtest
    from fx.backtest.disk_market import run_disk_backtest
    from fx.data import store
    from fx.strategies.ma_cross import MACross

    market = pd.concat([
        random_walk_m1(start="2019-02-25", days=6, seed=3),
        random_walk_m1(start="2019-03-09", days=4, seed=4),
    ], ignore_index=True)
    data, disk = tmp_path / "data", tmp_path / "disk"
    disk.mkdir()
    store.merge_write(data, "EURUSD", market)
    start = pd.Timestamp("2019-02-28", tz="UTC")
    end = pd.Timestamp("2019-03-12 03:17", tz="UTC")
    warm = start - pd.Timedelta(days=3)
    market = store.read_m1(data, "EURUSD")
    market = market.loc[(market.time >= warm) & (market.time + pd.Timedelta(minutes=1) <= end)]
    options = dict(symbol="EURUSD", spec=config.symbol("EURUSD"), timeframe=timeframe,
                   start=start, end=end, cost=CostModel("fixed", 1.2, 0.2),
                   sizing=Sizing("fixed", lots=0.1), initial_balance=10000,
                   segments=config.settings()["segments"])
    expected = run_backtest(market, MACross(fast=3, slow=8), **options)
    actual, rows = run_disk_backtest(disk, data, MACross(fast=3, slow=8), warm=warm, **options)
    assert rows == len(market)
    assert actual == expected


def test_memory_error_pauses_batch_and_retry_preserves_other_cases(tmp_path, monkeypatch):
    from fx.web import optimize_manager, optimize_remote

    app = App(tmp_path / "runs", tmp_path / "data", config.settings()["segments"], config.symbols(), {})
    jobs = JobManager(app)
    queue = Optimizer(jobs)
    queue._ensure_thread = lambda: None
    batch_id = "123456abcdef"
    case_request = {"start": "2019-01-01", "end": "2019-01-02"}
    batch = {"id": batch_id, "strategy": "demo", "worker": "windows-test", "status": "queued",
             "cases": [
                 {"id": "01", "status": "done", "message": "", "run_id": "existing"},
                 {"id": "02", "status": "queued", "message": "", "request": case_request},
                 {"id": "03", "status": "queued", "message": "", "request": case_request},
                 {"id": "04", "status": "failed", "message": "invalid parameters"},
             ]}
    (queue.root / batch_id).mkdir(parents=True)
    queue._write(batch)
    host = object()
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"windows-test": host})
    monkeypatch.setattr(optimize_manager, "probe", lambda _, **_k: {"status": "worker_ready"})
    monkeypatch.setattr(optimize_manager, "freeze_status", lambda _: {"status": "frozen"})
    dispatched = []

    def out_of_memory(host, request, root, app, tag, *, cancel_event=None):
        dispatched.append(tag)
        raise optimize_remote.WorkerMemoryError("Windows 記憶體不足")

    monkeypatch.setattr(optimize_remote, "run_remote", out_of_memory)
    try:
        queue._run_batch(batch)
        paused = queue.get("demo", batch_id)
        assert dispatched == [f"opt-{batch_id}-02"]
        assert paused["status"] == "paused"
        assert paused["can_retry_memory"]
        assert paused["cases"][2]["status"] == "queued"
        retried = queue.retry_memory("demo", batch_id)
        assert retried["status"] == "queued"
        assert [case["status"] for case in retried["cases"]] == ["done", "queued", "queued", "failed"]
        assert retried["cases"][0]["run_id"] == "existing"
    finally:
        queue.close()
        jobs.shutdown()


@pytest.mark.parametrize(("detail", "expected"), [
    ("Windows worker compute slot is busy", "辦公室計算名額已被佔用"),
    ("resource policy requires at least 8 GiB free physical and 4 GiB free commit; reserve is insufficient",
     "低於 8 GiB，或可提交記憶體低於 4 GiB"),
    ("Windows 可提交記憶體剩餘 800 MiB", "Windows 可提交記憶體剩餘 800 MiB"),
])
def test_worker_out_of_memory_details_map_to_actionable_pause_messages(detail, expected):
    from fx.web.optimize_remote import _memory_error_message

    message = _memory_error_message({"kind": "out_of_memory", "error": detail})

    assert message is not None and expected in message
    # Current workers send the same text with the explicit pre-start refusal code.
    explicit = _memory_error_message({"kind": "admission_refused", "reason": "slot_busy", "error": detail})
    assert explicit == message


def test_worker_non_memory_error_is_not_paused_as_resource_failure():
    from fx.web.optimize_remote import _memory_error_message

    assert _memory_error_message({"kind": "backtest_failed", "error": "bad request"}) is None


# ── 控制台准入閘門：排空期間不開始下一個調優案例（2026-12-09 重啟排不空）──────────
def _frozen_demo(tmp_path):
    strategy = copy_demo(tmp_path / "strategies")
    sheet_hash, code_hash = current_hashes(strategy)
    frozen = {"version": 1, "sheet_sha256": sheet_hash, "code_sha256": code_hash}
    (strategy / "凍結.json").write_text(json.dumps({"current": frozen}), encoding="utf-8")
    return strategy


def _write_case_result(app, tag):
    out = app.runs_dir / tag
    out.mkdir(parents=True)
    (out / "params.json").write_text(json.dumps({
        "cost_model": "data", "spread_pips": None, "slippage_pips": 0.0,
        "initial_balance": 10000.0, "sizing": "risk", "risk_pct": 1.0, "lots": None,
    }))
    (out / "summary.json").write_text('{"n_trades":0}')
    return tag


def _wait_until(predicate, timeout=12.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.mark.parametrize("worker", [None, "windows-test"], ids=["local", "remote"])
def test_closed_gate_holds_next_case_queued_then_resumes(tmp_path, monkeypatch, worker):
    """A batch already past admission must not start its next case while a stop drains."""
    from fx.operations.admission import AdmissionGate
    from fx.web import optimize_manager, optimize_remote
    from fx.web.optimize_manager import WAITING_FOR_ADMISSION

    strategy = _frozen_demo(tmp_path)
    st = config.settings()
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=st["segments"],
              symbols=config.symbols(), registry={}, strategies_dir=strategy.parent)
    app.runs_dir.mkdir(parents=True)
    gate = AdmissionGate(tmp_path / "ops")
    started, first_running, finish_first = [], threading.Event(), threading.Event()

    def launch(tag):
        started.append(tag)
        if len(started) == 1:
            first_running.set()
            assert finish_first.wait(10)
        return _write_case_result(app, tag)

    class LocalJobs:
        """JobManager stand-in at the subprocess boundary: one submitted job per started case."""
        def __init__(self):
            self.app, self.done = app, {}

        def _find_run(self, _stdout, _tag):
            return None

        def submit_validated(self, _request, *, strategy_root, tag, entrypoint):
            jid = f"{len(self.done):08x}"
            self.done[jid] = {"status": "done", "run_id": launch(tag), "message": ""}
            return {"id": jid}

        def get(self, jid):
            return self.done[jid]

    host = SimpleNamespace(enabled=True)
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"windows-test": host})
    monkeypatch.setattr(optimize_manager, "probe", lambda *_a, **_k: {"status": "worker_ready"})
    monkeypatch.setattr(optimize_remote, "run_remote",
                        lambda _h, _r, _root, _app, tag, *, cancel_event=None: launch(tag))
    queue = Optimizer(LocalJobs(), admission=gate)
    body = {"start": "2019-01-07", "end": "2019-01-09", "worker": worker, "values": {"fast": [11, 12]}}
    token = "t" * 32
    try:
        batch = queue.submit(strategy.name, body)
        assert first_running.wait(10)
        # The stop closes the gate while case 01 is running; the drain must see only that case.
        gate.close(token, timeout=2)
        finish_first.set()
        assert _wait_until(lambda: queue.get(strategy.name, batch["id"])["cases"][0]["status"] == "done")
        assert _wait_until(lambda: queue.get(strategy.name, batch["id"])["message"] == WAITING_FOR_ADMISSION)
        time.sleep(0.5)
        held = queue.get(strategy.name, batch["id"])
        assert len(started) == 1
        assert held["status"] == "queued"
        assert [c["status"] for c in held["cases"]] == ["done", "queued", "queued"]
        assert not gate.status()["active"]
        # Release only: the queue notices on its own poll and finishes the remaining cases.
        gate.release(token)
        assert _wait_until(lambda: queue.get(strategy.name, batch["id"])["status"] == "done")
        assert len(started) == 3
        assert [c["status"] for c in queue.get(strategy.name, batch["id"])["cases"]] == ["done"] * 3
    finally:
        finish_first.set()
        queue.close()


def test_closed_gate_does_not_spawn_queued_remote_batch(tmp_path, monkeypatch):
    """A queued batch is not even probed (no SSH, no thread) while the gate is closed."""
    from fx.operations.admission import AdmissionGate
    from fx.web import optimize_manager, optimize_remote
    from fx.web.optimize_manager import WAITING_FOR_ADMISSION

    strategy = _frozen_demo(tmp_path)
    st = config.settings()
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path / "data", segments=st["segments"],
              symbols=config.symbols(), registry={}, strategies_dir=strategy.parent)
    app.runs_dir.mkdir(parents=True)
    gate = AdmissionGate(tmp_path / "ops")
    probes, started = [], []
    host = SimpleNamespace(enabled=True)
    monkeypatch.setattr(optimize_manager, "load_hosts", lambda _: {"windows-test": host})
    monkeypatch.setattr(optimize_manager, "probe",
                        lambda *_a, **_k: probes.append(1) or {"status": "worker_ready"})
    monkeypatch.setattr(optimize_remote, "run_remote",
                        lambda _h, _r, _root, _app, tag, *, cancel_event=None:
                        started.append(tag) or _write_case_result(app, tag))
    queue = Optimizer(SimpleNamespace(app=app, _find_run=lambda *_: None), admission=gate)
    token = "u" * 32
    try:
        gate.close(token, timeout=1)
        batch = queue.submit(strategy.name, {"start": "2019-01-07", "end": "2019-01-09",
                                             "worker": "windows-test", "values": {"fast": [11]}})
        assert _wait_until(lambda: queue.get(strategy.name, batch["id"])["message"] == WAITING_FOR_ADMISSION)
        time.sleep(0.5)
        assert not probes and not started
        assert queue.get(strategy.name, batch["id"])["status"] == "queued"
        gate.release(token)
        queue.admission_released()
        assert _wait_until(lambda: queue.get(strategy.name, batch["id"])["status"] == "done")
        assert len(started) == 2 and probes
    finally:
        queue.close()


def test_batch_scan_reuses_unchanged_files_beyond_app_cache_size(tmp_path, monkeypatch):
    """上百份 batch.json 時，派發迴圈每輪不重新解析未變的檔案；改寫或刪除即時反映。"""
    from fx.web import optimize_manager

    app = App(tmp_path / "runs", tmp_path / "data", SYNTH_TUNE, config.symbols(), {}, strategies_dir=tmp_path / "strategies")
    manager = Optimizer(SimpleNamespace(app=app))
    ids = [f"{i:012x}" for i in range(100)]
    for i in ids:
        (manager.root / i).mkdir(parents=True)
        (manager.root / i / "batch.json").write_text(json.dumps({"id": i, "status": "done"}), encoding="utf-8")
    assert all(optimize_manager.BATCH_RE.fullmatch(i) for i in ids)
    parsed = []
    real_loads = optimize_manager.json.loads
    monkeypatch.setattr(optimize_manager.json, "loads", lambda text, *a, **k: parsed.append(1) or real_loads(text, *a, **k))
    assert len(list(manager._batches())) == 100 and len(parsed) == 100
    assert len(list(manager._batches())) == 100 and len(parsed) == 100      # 第二輪零解析
    target = manager.root / ids[7] / "batch.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps({"id": ids[7], "status": "queued"}), encoding="utf-8")
    os.replace(tmp, target)
    shutil.rmtree(manager.root / ids[9])
    rows = {b["id"]: b for b in manager._batches()}
    assert len(parsed) == 101 and rows[ids[7]]["status"] == "queued" and ids[9] not in rows
    assert target in manager._batch_cache and (manager.root / ids[9] / "batch.json") not in manager._batch_cache
