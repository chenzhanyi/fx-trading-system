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
