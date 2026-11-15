"""The browser screening endpoint dispatches a version-bound CLI job without running real screens."""
from __future__ import annotations

import http.client
import json
import threading
import time

import pytest

from fx.data import config
from fx.stratgen.sheet import file_sha256, sheet_sha256
from fx.web.optimize_manager import Optimizer
from fx.web.screen_jobs import ScreenJobManager
from fx.web.server import Server, make_server
from fx.web.worker_slots import WorkerSlots

from screen_util import freeze_now, make_strategy


def _request(server, method, path, payload=None, token=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    headers = {"Host": f"127.0.0.1:{server.server_address[1]}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-FX-Token"] = token
    conn.request(method, path, json.dumps(payload) if payload is not None else None, headers)
    response = conn.getresponse()
    result = json.loads(response.read())
    conn.close()
    return response.status, result


@pytest.fixture
def screen_site(tmp_path, monkeypatch):
    root = tmp_path / "strategies"
    d = root / "sample"
    d.mkdir(parents=True)
    sheet = d / "規則單.md"
    sheet.write_text("# Sample\n\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | EURUSD |\n| 判定週期 | M1 |\n")
    code = d / "strategy.py"
    code.write_text("class Strategy:\n    def on_bar(self, ctx): return None\n")
    sh, cs = sheet_sha256(sheet), file_sha256(code)
    (d / "凍結.json").write_text(json.dumps({"current": {"version": 1, "date": "2026-11-14",
                                                         "frozen_at": "2026-11-14T00:00:00Z",
                                                         "sheet_sha256": sh, "code_sha256": cs}}))
    started, release = threading.Event(), threading.Event()
    monkeypatch.setattr(Server, "screen_worker_inventory", lambda _: [])

    def fake_runner(argv, env, cwd, *, on_start, on_progress):
        on_progress("門 1–2：調參段基準回測")
        on_progress('@screen-progress {"completed":0,"total":1,"worker":"local"}')
        started.set()
        release.wait(5)
        result = {"code": "sample", "version": 1, "sheet_sha256": sh, "code_sha256": cs,
                  "screened_at": "2026-11-14T00:00:00+00:00", "passed": False, "stopped_at": 1,
                  "gates": {"1": {"status": "fail"}}}
        (d / "篩選記錄.json").write_text(json.dumps(result))
        return 0, "篩選已完成"

    server = make_server(0, runs_dir=tmp_path / "runs", data_dir=tmp_path / "data",
                         segments={"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
                                   "holdout": ["2024-01-01", None]}, symbols=config.symbols(), registry={},
                         strategies_dir=root, gen=None, token="screen-token", screen_runner=fake_runner,
                         console_opts={"roadmap_path": config.ROOT / "config" / "roadmap.yaml",
                                       "holdout_log": tmp_path / "h", "validation_log": tmp_path / "v",
                                       "cache_dir": tmp_path / "cache", "settings": config.settings(),
                                       "git_root": tmp_path, "bridge_state": tmp_path / "bridge.json",
                                       "live_dir": tmp_path / "live"})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, started, release
    release.set()
    server.shutdown()
    server.server_close()
    server.jobs.shutdown()


def test_screen_job_auth_duplicate_progress_and_current_result(screen_site):
    server, started, release = screen_site
    path = "/api/screen/sample/job"
    assert _request(server, "POST", path, {"version": 1})[0] == 403
    status, initial = _request(server, "GET", path)
    assert status == 200 and initial["state"] == "idle" and initial["eligible"] is True
    status, queued = _request(server, "POST", path, {"version": 1}, "screen-token")
    assert status == 202 and queued["state"] == "queued" and queued["id"]
    assert started.wait(3)
    status, running = _request(server, "GET", path)
    assert status == 200 and running["state"] == "running" and "門 1" in running["progress"]
    assert running["progress_detail"] == {"completed": 0, "total": 1, "worker": "local"}
    assert running["worker"] == "local" and running["worker_requested"] == "auto"
    assert running["eligible"] is False
    assert _request(server, "POST", path, {"version": 1}, "screen-token")[0] == 409
    release.set()
    for _ in range(100):
        status, done = _request(server, "GET", path)
        if done["state"] == "done":
            break
        time.sleep(0.02)
    assert done["state"] == "done" and done["record_state"] == "current"
    assert done["record_version"] == 1 and "record" not in done
    assert done["eligible"] is False
    assert _request(server, "POST", path, {"version": 1}, "screen-token")[0] == 409


def test_screen_job_rejects_wrong_version_and_bad_json(screen_site):
    server, _, _ = screen_site
    path = "/api/screen/sample/job"
    assert _request(server, "POST", path, {"version": 2}, "screen-token")[0] == 409
    assert _request(server, "POST", path, {"version": True}, "screen-token")[0] == 400
    assert _request(server, "POST", path, {"version": 1, "rerun": True}, "screen-token")[0] == 400


def test_screen_batch_partial_results_and_existing_record(screen_site):
    server, started, _ = screen_site
    base = server.app.strategies_dir
    old = make_strategy(base, "historical")
    hashes = json.loads((old / "凍結.json").read_text())["current"]
    (old / "篩選記錄.json").write_text(json.dumps({**hashes, "name": "歷史篩選",
                                               "screened_at": "2026-11-14T10:00:00+00:00"}))
    make_strategy(base, "unfrozen", frozen=False)
    path = "/api/screen/jobs"
    items = [{"code": code, "version": version} for code, version in (
        ("sample", 1), ("sample", 1), ("historical", 1), ("sample", 2), ("missing", 1), ("sample", False))]
    assert _request(server, "POST", path, {"items": items})[0] == 403
    assert _request(server, "POST", path, {"items": items, "worker": "unknown"}, "screen-token")[0] == 400
    status, payload = _request(server, "POST", path, {"items": items, "worker": "local"}, "screen-token")
    assert status == 202
    assert [job["code"] for job in payload["jobs"]] == ["sample"]
    assert [item["status"] for item in payload["rejected"]] == ["skipped", "skipped", "rejected", "rejected", "rejected"]
    assert started.wait(3)
    status, listing = _request(server, "GET", path)
    assert status == 200 and listing["summary"]["running"] == 1 and listing["summary"]["done"] == 1
    assert [(job["code"], job["state"]) for job in listing["jobs"]] == [("sample", "running"), ("historical", "done")]
    assert listing["jobs"][1]["source"] == "record" and listing["jobs"][1]["worker"] is None
    assert not any(s["eligible"] for s in listing["strategies"])
    status, result = _request(server, "GET", "/api/status")
    assert status == 200 and result["screen"]["running"] == 1 and result["screen"]["active"][0]["code"] == "sample"


def test_screen_queue_restores_waiting_jobs_and_interrupts_running(tmp_path):
    root, state = tmp_path / "strategies", tmp_path / "_screen"
    make_strategy(root, "waiting")
    make_strategy(root, "started")
    make_strategy(root, "later")
    host = {"id": "laptop", "state": "offline", "enabled": True}
    started, release, dispatched = threading.Event(), threading.Event(), []

    def runner(argv, env, cwd, *, on_start, on_progress):
        dispatched.append((argv[-1], env["FX_SCREEN_WORKER"]))
        started.set()
        release.wait(2)
        return 1, "fake failure"

    def manager():
        return ScreenJobManager(root, tmp_path / "data", state_dir=state,
                                worker_inventory=lambda: [host.copy()], runner=runner)

    first = manager()
    try:
        waiting = first.submit("waiting", 1, "laptop")
        ran = first.submit("started", 1, "local")
        assert started.wait(3)
        assert first.get("waiting")["message"] == "等待工作站 laptop 就緒"
        later = first.submit("later", 1, "laptop")
        stopped = threading.Thread(target=first.shutdown)
        stopped.start()
        for _ in range(100):
            if first.get("started")["state"] == "interrupted":
                break
            time.sleep(0.01)
        assert first.get("started")["state"] == "interrupted"
    finally:
        release.set()
        first.shutdown()
    stopped.join()
    host.update(state="ready", hostname="筆電")
    second = manager()
    try:
        for _ in range(100):
            if second.get("later")["state"] == "error":
                break
            time.sleep(0.02)
        assert dispatched == [("started", "local"), ("waiting", "laptop"), ("later", "laptop")]
        assert second.get("started")["id"] == ran["id"] and second.get("started")["state"] == "interrupted"
        assert second.get("waiting")["id"] == waiting["id"] and second.get("waiting")["worker_label"] == "筆電"
        assert second.get("later")["id"] == later["id"] and second.get("later")["state"] == "error"
    finally:
        second.shutdown()


def test_screen_queue_refuses_same_version_with_changed_snapshot(tmp_path):
    root, state = tmp_path / "strategies", tmp_path / "_screen"
    d = make_strategy(root, "changed")
    host = {"id": "laptop", "state": "offline", "enabled": True}
    calls = []

    def runner(*args, **kwargs):
        calls.append(args)
        raise AssertionError("changed snapshot was dispatched")

    def manager():
        return ScreenJobManager(root, tmp_path / "data", state_dir=state,
                                worker_inventory=lambda: [host.copy()], runner=runner)

    first = manager()
    try:
        first.submit("changed", 1, "laptop")
    finally:
        first.shutdown()
    code = d / "strategy.py"
    code.write_text(code.read_text() + "\n# changed\n")
    freeze_now(d)
    host["state"] = "ready"
    second = manager()
    try:
        for _ in range(100):
            if second.get("changed")["state"] == "error":
                break
            time.sleep(0.02)
        job = second.get("changed")
        assert not calls and job["state"] == "error" and "改變" in job["message"]
    finally:
        second.shutdown()


def test_screen_queue_runs_two_workers_and_waits_when_both_are_busy(tmp_path):
    root = tmp_path / "strategies"
    codes = ("alpha", "beta", "gamma")
    for code in codes:
        make_strategy(root, code)
    entered = {code: threading.Event() for code in codes}
    release = {code: threading.Event() for code in codes}
    dispatched = {}
    hosts = [{"id": wid, "state": "ready", "enabled": True} for wid in ("office", "laptop")]

    def runner(argv, env, cwd, *, on_start, on_progress):
        code = argv[-1]
        dispatched[code] = env["FX_SCREEN_WORKER"]
        entered[code].set()
        release[code].wait(5)
        return 1, "test finished"

    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: hosts, runner=runner)
    try:
        result = manager.submit_batch([{"code": code, "version": 1} for code in codes])
        assert len(result["jobs"]) == 3
        assert entered["alpha"].wait(3) and entered["beta"].wait(3)
        assert dispatched == {"alpha": "office", "beta": "laptop"}
        assert not entered["gamma"].is_set()
        assert manager.listing()["summary"]["running"] == 2
        waiting = manager.get("gamma")
        assert waiting["state"] == "queued" and "空出" in waiting["message"]
        workers = {row["id"]: row for row in manager.workers()}
        assert workers["office"]["occupancy"] == workers["laptop"]["occupancy"] == "screen"
        assert workers["local"]["available"] and not workers["auto"]["available"]
        release["alpha"].set()
        assert entered["gamma"].wait(3)
        assert dispatched["gamma"] == "office"
        assert manager.get("beta")["state"] == "running"
    finally:
        for event in release.values():
            event.set()
        manager.shutdown()


def test_screen_admission_checks_live_pause_instead_of_cached_ready(tmp_path):
    root = tmp_path / "strategies"
    make_strategy(root, "paused")
    resumed = threading.Event()
    started = threading.Event()
    ready = {"id": "office", "state": "ready", "enabled": True}

    def runner(argv, env, cwd, *, on_start, on_progress):
        assert env["FX_SCREEN_WORKER"] == "office"
        started.set()
        return 1, "test finished"

    manager = ScreenJobManager(
        root, tmp_path / "data", worker_inventory=lambda: [ready],
        dispatch_inventory=lambda: [ready if resumed.is_set() else dict(ready, state="paused")], runner=runner)
    try:
        manager.submit("paused", 1, "auto")
        deadline = time.monotonic() + 3
        while "恢復接收" not in manager.get("paused")["message"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "恢復接收" in manager.get("paused")["message"]
        assert not started.is_set()
        resumed.set()
        assert started.wait(3)
    finally:
        manager.shutdown()


def test_screen_and_optimizer_share_a_worker_slot(tmp_path, monkeypatch):
    from types import SimpleNamespace

    root = tmp_path / "strategies"
    make_strategy(root, "sample")
    slots = WorkerSlots()
    screen_started, screen_release = threading.Event(), threading.Event()
    optimizer_started, optimizer_release = threading.Event(), threading.Event()
    host = {"id": "office", "state": "ready", "enabled": True}

    def runner(*args, **kwargs):
        screen_started.set()
        screen_release.wait(5)
        return 1, "test finished"

    def run_batch(batch):
        batch["status"] = "running"
        optimizer_started.set()
        optimizer_release.wait(5)
        with optimizer.lock:
            batch["status"] = "done"
            optimizer.active.remove("office")
            slots.release("office", "optimize")

    jobs = SimpleNamespace(app=SimpleNamespace(runs_dir=tmp_path / "runs"))
    optimizer = Optimizer(jobs, worker_slots=slots)
    batch = {"created": "2026-11-14", "worker": "office", "status": "queued"}
    monkeypatch.setattr(optimizer, "_batches", lambda: [batch])
    monkeypatch.setattr(optimizer, "_run_batch", run_batch)
    manager = ScreenJobManager(root, tmp_path / "data", worker_inventory=lambda: [host], worker_slots=slots,
                               runner=runner)
    try:
        manager.submit("sample", 1, "office")
        assert screen_started.wait(3)
        with optimizer.lock:
            optimizer._ensure_thread()
        assert not optimizer_started.wait(0.2)
        assert slots.owners() == {"office": "screen"}
        screen_release.set()
        for _ in range(100):
            if not slots.owners():
                break
            time.sleep(0.01)
        optimizer.wake.set()
        assert optimizer_started.wait(3)
        assert slots.owners() == {"office": "optimize"}
        manager.submit("sample", 1, "office")
        assert manager.get("sample")["state"] == "queued"
        assert next(row for row in manager.workers() if row["id"] == "office")["occupancy"] == "optimize"
    finally:
        screen_release.set()
        optimizer_release.set()
        manager.shutdown()
        optimizer.close()


def test_screen_shutdown_signals_running_workers_together(tmp_path, monkeypatch):
    root, state_dir = tmp_path / "strategies", tmp_path / "runs" / "_screen"
    codes = ("alpha", "beta")
    for code in codes:
        make_strategy(root, code)
    starts = {code: threading.Event() for code in codes}
    cancelled = {code: threading.Event() for code in codes}
    both_cancelling = threading.Barrier(2)
    hosts = [{"id": wid, "state": "ready", "enabled": True} for wid in ("office", "laptop")]

    def runner(argv, env, cwd, *, on_start, on_progress):
        code = argv[-1]
        on_start(code)
        starts[code].set()
        cancelled[code].wait(5)
        return 1, "test finished"

    def terminate(code):
        both_cancelling.wait(timeout=3)
        cancelled[code].set()

    manager = ScreenJobManager(root, tmp_path / "data", state_dir=state_dir, worker_inventory=lambda: hosts,
                               runner=runner)
    monkeypatch.setattr(manager, "_terminate", terminate)
    try:
        manager.submit_batch([{"code": code, "version": 1} for code in codes])
        assert all(event.wait(3) for event in starts.values())
    finally:
        manager.shutdown()
    assert all(event.is_set() for event in cancelled.values())
    payload = json.loads((state_dir / "jobs.json").read_text())
    assert [job["state"] for job in payload["jobs"]] == ["interrupted", "interrupted"]
