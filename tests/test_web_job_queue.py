"""Focused admission and idempotency tests for Web backtest jobs."""
from pathlib import Path
from contextlib import nullcontext
from email.message import Message
from io import BytesIO
import json
from threading import RLock
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest

from fx.web.api import ApiError, App
from fx.web.jobs import JobManager
from fx.strategies import REGISTRY
from fx.data import config
from fx.web.server import Handler


SEGMENTS = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
            "holdout": ["2024-01-01", None]}


def _app(tmp_path):
    runs, data = tmp_path / "runs", tmp_path / "data"
    runs.mkdir()
    data.mkdir()
    return App(runs_dir=runs, data_dir=data, segments=SEGMENTS, symbols=config.symbols(), registry=REGISTRY)


def _request(slippage=0.0):
    return {"strategy": "ma_cross", "symbol": "EURUSD", "tf": "M15", "start": "2023-12-01",
            "end": "2023-12-20", "cost": "data", "spread": None, "slippage": slippage,
            "sizing": "risk", "size": 0.5, "balance": 10000.0, "params": {}, "base_run": None}


def test_same_request_replays_active_job_and_key_mismatch_conflicts(tmp_path):
    manager = JobManager(_app(tmp_path), workers=0, queue_capacity=3)
    try:
        first = manager.submit_validated(_request(), idempotency_key="client-1")
        replay = manager.submit_validated(_request(), idempotency_key="client-1")
        assert replay["id"] == first["id"] and replay["deduplicated"] is True
        before = (len(manager.jobs), manager._q.qsize())
        with pytest.raises(ApiError) as exc:
            manager.submit_validated(_request(0.2), idempotency_key="client-1")
        assert exc.value.status == 409 and "不同回測內容" in exc.value.message
        assert (len(manager.jobs), manager._q.qsize()) == before
    finally:
        manager.shutdown()


def test_queue_full_rejects_without_mutating_jobs_or_queue(tmp_path):
    manager = JobManager(_app(tmp_path), workers=0, queue_capacity=2)
    try:
        manager.submit_validated(_request(0.0))
        manager.submit_validated(_request(0.1))
        before = (len(manager.jobs), manager._q.qsize(), list(manager._order))
        with pytest.raises(ApiError) as exc:
            manager.submit_validated(_request(0.2))
        assert exc.value.status == 429 and "佇列已滿" in exc.value.message
        assert (len(manager.jobs), manager._q.qsize(), list(manager._order)) == before
    finally:
        manager.shutdown()


def test_identical_unkeyed_web_requests_are_deduplicated(tmp_path):
    manager = JobManager(_app(tmp_path), workers=0, queue_capacity=1)
    try:
        first = manager.submit_validated(_request())
        replay = manager.submit_validated(_request())
        assert replay["id"] == first["id"]
        assert replay["deduplicated"] is True
        assert len(manager.jobs) == 1 and manager._q.qsize() == 1
    finally:
        manager.shutdown()


def test_concurrent_replays_and_distinct_submissions_obey_capacity(tmp_path):
    manager = JobManager(_app(tmp_path), workers=0, queue_capacity=3)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _i: manager.submit_validated(_request()), range(8)))
        assert len({result["id"] for result in results}) == 1
        assert len(manager.jobs) == 1 and manager._q.qsize() == 1

        manager.submit_validated(_request(0.1))
        manager.submit_validated(_request(0.2))
        before = (len(manager.jobs), manager._q.qsize(), list(manager._order))
        with pytest.raises(ApiError) as exc:
            manager.submit_validated(_request(0.3))
        assert exc.value.status == 429
        assert (len(manager.jobs), manager._q.qsize(), list(manager._order)) == before
    finally:
        manager.shutdown()


def _handler(manager, body, token=None, key=None):
    payload = json.dumps(body).encode()
    handler = Handler.__new__(Handler)
    headers = Message()
    headers["Host"] = "127.0.0.1:8000"
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(payload))
    if token is not None:
        headers["X-FX-Token"] = token
    if key is not None:
        headers["Idempotency-Key"] = key
    handler.headers = headers
    handler.rfile = BytesIO(payload)
    handler.path = "/api/jobs"
    handler.server = SimpleNamespace(token="secret", app=manager.app, jobs=manager,
                                     _admission_lock=RLock(), _admission_closed=False,
                                     admission_gate=SimpleNamespace(work_lease=lambda _name: nullcontext()))
    handler._json = lambda status, obj: setattr(handler, "response", (status, obj))
    return handler


def _form(slippage=0.0):
    return {"strategy": "ma_cross", "symbol": "EURUSD", "tf": "M15", "start": "2023-12-01",
            "end": "2023-12-20", "cost": "data", "slippage": slippage, "sizing": "risk",
            "risk": 0.5, "balance": 10000.0, "params": {}}


def _http_preview(manager, form):
    handler = _handler(manager, form, token="secret")
    handler.path = "/api/jobs/preview"
    handler._dispatch("POST")
    assert handler.response[0] == 200
    return handler.response[1]


def test_http_job_token_replay_conflict_and_full_do_not_mutate_on_rejection(tmp_path):
    manager = JobManager(_app(tmp_path), workers=0, queue_capacity=1)
    try:
        form = _form()
        denied = _handler(manager, form)
        denied._dispatch("POST")
        assert denied.response[0] == 403
        assert not manager.jobs and manager._q.qsize() == 0

        first = _handler(manager, form, token="secret", key="http-1")
        first._dispatch("POST")
        assert first.response[0] == 202
        replay = _handler(manager, form, token="secret", key="http-1")
        replay._dispatch("POST")
        assert replay.response[0] == 200 and replay.response[1]["id"] == first.response[1]["id"]
        assert replay.response[1]["deduplicated"] is True

        before = (len(manager.jobs), manager._q.qsize())
        wrong_token = _handler(manager, _form(0.15), token="wrong", key="http-2")
        wrong_token._dispatch("POST")
        assert wrong_token.response[0] == 403
        assert (len(manager.jobs), manager._q.qsize()) == before
        mismatch = _handler(manager, _form(0.2), token="secret", key="http-1")
        mismatch._dispatch("POST")
        assert mismatch.response[0] == 409
        full = _handler(manager, _form(0.3), token="secret", key="http-2")
        full._dispatch("POST")
        assert full.response[0] == 429
        assert (len(manager.jobs), manager._q.qsize()) == before
    finally:
        manager.shutdown()


@pytest.mark.parametrize("token", [None, "wrong"])
def test_http_preview_requires_token_without_mutating_jobs_or_queue(tmp_path, token):
    manager = JobManager(_app(tmp_path), workers=0, queue_capacity=1)
    try:
        handler = _handler(manager, {"base_run": "20240101-000000_x"}, token=token)
        handler.path = "/api/jobs/preview"
        before = (len(manager.jobs), manager._q.qsize(), list(manager._order))
        handler._dispatch("POST")
        assert handler.response[0] == 403
        assert (len(manager.jobs), manager._q.qsize(), list(manager._order)) == before
    finally:
        manager.shutdown()


@pytest.mark.parametrize("idempotency_key", [None, "same-form"])
def test_same_http_form_deduplicates_when_default_commission_changes(tmp_path, monkeypatch, idempotency_key):
    manager = JobManager(_app(tmp_path), workers=0, queue_capacity=3)
    try:
        import fx.data.config as config_module
        current = {"commission_usd_per_lot": 0.0}
        monkeypatch.setattr(config_module, "settings", lambda: {"backtest": current})
        form = _form()
        first = _handler(manager, form, token="secret", key=idempotency_key)
        first._dispatch("POST")
        assert first.response[0] == 202
        first_job_id = first.response[1]["id"]
        assert manager.jobs[first_job_id]["request"]["commission_usd_per_lot"] == 0.0
        current["commission_usd_per_lot"] = 1.0
        replay = _handler(manager, form, token="secret", key=idempotency_key)
        replay._dispatch("POST")
        assert replay.response[0] == 200
        assert replay.response[1]["id"] == first_job_id
        assert replay.response[1]["deduplicated"] is True
        assert manager.jobs[first_job_id]["request"]["commission_usd_per_lot"] == 0.0
        assert len(manager.jobs) == 1 and manager._q.qsize() == 1
    finally:
        manager.shutdown()


@pytest.mark.parametrize("idempotency_key", [None, "same-rerun-key"])
def test_confirmed_http_rerun_replays_before_revalidating_changed_default(
        tmp_path, monkeypatch, idempotency_key):
    app = _app(tmp_path)
    source_dir = app.runs_dir / "old-run"
    source_dir.mkdir()
    (source_dir / "params.json").write_text(json.dumps({
        "strategy_key": "ma_cross", "symbol": "EURUSD", "timeframe": "H1",
        "start": "2020-01-01T00:00:00+00:00", "end": "2020-02-01T00:00:00+00:00",
        "cost_model": "data", "spread_pips": None, "slippage_pips": 0.2,
        "sizing": "risk", "risk_pct": 0.5, "lots": None, "initial_balance": 10000,
        "strategy_params": {}, "strategy_freeze": {"status": "builtin"},
    }), encoding="utf-8")
    manager = JobManager(app, workers=0, queue_capacity=3)
    current = {"warmup_days": 30}
    monkeypatch.setattr(config, "settings", lambda: {"backtest": current})
    try:
        form = {**_form(), "base_run": "old-run", "tf": "H1"}
        confirmed_preview = _http_preview(manager, form)
        confirmed = {**form, "preview_fingerprint": confirmed_preview["fingerprint"]}
        first = _handler(manager, confirmed, token="secret", key=idempotency_key)
        first._dispatch("POST")
        assert first.response[0] == 202
        first_id = first.response[1]["id"]
        assert first.response[1]["status"] == "queued"
        assert first.response[1]["request"]["warmup_days"] == 30
        assert first.response[1]["request"]["rerun_audit"]["fingerprint"] == confirmed_preview["fingerprint"]

        current["warmup_days"] = 7
        replay = _handler(manager, confirmed, token="secret", key=idempotency_key)
        replay._dispatch("POST")
        assert replay.response[0] == 200
        assert replay.response[1]["id"] == first_id and replay.response[1]["deduplicated"] is True
        assert replay.response[1]["status"] == "queued"
        assert replay.response[1]["request"]["warmup_days"] == 30
        assert replay.response[1]["request"]["rerun_audit"]["fingerprint"] == confirmed_preview["fingerprint"]
        assert len(manager.jobs) == 1 and manager._q.qsize() == 1

        changed_preview = _http_preview(manager, form)
        fresh_form = {**form, "preview_fingerprint": changed_preview["fingerprint"]}
        if idempotency_key is None:
            stale = _handler(manager, confirmed, token="secret", key="stale-fingerprint-key")
            stale._dispatch("POST")
            assert stale.response[0] == 409
            assert "重跑條件已變更" in stale.response[1]["error"]
            fresh_key = None
        else:
            conflict = _handler(manager, fresh_form, token="secret", key=idempotency_key)
            conflict._dispatch("POST")
            assert conflict.response[0] == 409
            assert "冪等鍵已用於不同回測內容" in conflict.response[1]["error"]
            fresh_key = "new-rerun-key"
        fresh = _handler(manager, fresh_form, token="secret", key=fresh_key)
        fresh._dispatch("POST")
        assert fresh.response[0] == 202 and fresh.response[1]["id"] != first_id
        assert fresh.response[1]["request"]["warmup_days"] == 7
        assert fresh.response[1]["request"]["rerun_audit"]["fingerprint"] == changed_preview["fingerprint"]
    finally:
        manager.shutdown()


def test_optimizer_retries_submission_after_queue_full_and_finishes_case(tmp_path, monkeypatch):
    from fx.web import optimize_manager
    from fx.web.optimize_manager import Optimizer

    app = _app(tmp_path)
    jobs = JobManager(app, workers=0)
    optimizer = Optimizer(jobs)
    optimizer._ensure_thread = lambda: None
    optimizer._market_files = lambda _request: None
    optimizer._pip_metrics = lambda *_a: {}
    monkeypatch.setattr(optimize_manager, "freeze_status", lambda _p: {"status": "frozen"})
    import pandas as pd
    monkeypatch.setattr(optimize_manager, "segment_range", lambda *_a: (
        pd.Timestamp("2023-01-01", tz="UTC"), pd.Timestamp("2025-01-01", tz="UTC")))
    attempts = []
    def submit(*_a, **_k):
        attempts.append(1)
        if len(attempts) == 1:
            raise ApiError(429, "回測佇列已滿")
        return {"id": "1234abcd"}
    jobs.submit_validated = submit
    def get(_jid):
        return {"status": "done", "run_id": "20260101-000000_test"}
    jobs.get = get
    run = app.runs_dir / "20260101-000000_test"
    run.mkdir()
    (run / "params.json").write_text(json.dumps({"cost_model": "data", "spread_pips": None,
        "slippage_pips": 0.0, "commission_usd_per_lot": 0.0, "trade_through_pips": 0.0,
        "initial_balance": 10000.0, "sizing": "risk", "risk_pct": 0.5, "lots": None}), encoding="utf-8")
    (run / "summary.json").write_text(json.dumps({"n_trades": 1, "net_pnl_usd": 2.0,
        "max_drawdown_pct": 0.0, "expectancy_usd": 2.0, "win_rate": 1.0}), encoding="utf-8")
    batch_id = "123456abcdef"
    batch_dir = optimizer.root / batch_id
    batch_dir.mkdir(parents=True)
    request = {"start": "2023-12-01", "end": "2023-12-20", "symbol": "EURUSD", "tf": "M15",
        "cost": "data", "spread": None, "slippage": 0.0, "balance": 10000.0, "sizing": "risk", "size": 0.5,
        "commission_usd_per_lot": 0.0, "trade_through_pips": 0.0}
    batch = {"id": batch_id, "strategy": "demo", "worker": None, "status": "queued", "created": "now", "cases": [
        {"id": "01", "status": "queued", "message": "", "request": request}]}
    try:
        optimizer._run_batch(batch)
        saved = optimizer.get("demo", batch_id)
        assert len(attempts) == 2
        assert saved["status"] == "done" and saved["cases"][0]["status"] == "done", saved.get("cases")
        assert saved["cases"][0]["run_id"] == "20260101-000000_test"
    finally:
        optimizer.close()
        jobs.shutdown()
