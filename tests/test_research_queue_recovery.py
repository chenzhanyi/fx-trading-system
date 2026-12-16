"""Research-owner cutover, durable admission and recovery with synthetic jobs and stations."""
from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.compute_pool import ComputePool
from fx.operations.admission import AdmissionGate
from fx.web import market_prewarm, optimize_remote as remote
from fx.web.api import ApiError, App
from fx.web.jobs import JobManager
from fx.web.optimize_manager import Optimizer
from fx.web.screen_jobs import ScreenJobManager
from screen_util import mark_tuned
from test_compute_pool import _cfg
from test_formal_tuning_dispatch import add_frozen, commit_strategies, enable_two_rounds


def wait_for(check, timeout=8):
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, "fixture timed out"
        time.sleep(0.015)
    return value


def manual_request():
    return {"strategy": "synthetic", "symbol": "EURUSD", "tf": "H1", "start": "2018-01-01", "end": "2018-02-01",
            "cost": "data", "spread": None, "slippage": 0., "sizing": "fixed", "size": 1., "balance": 1000.,
            "params": {}, "base_run": None}


def manual_app(root, fd):
    segments = {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"],
                "holdout": ["2024-01-01", None]}
    app = App(root / "runs", root / "data", segments, {"EURUSD": {}}, {}, strategies_dir=root / "strategies")
    app.research_owner_fd = fd
    return app


RUN_PARAMS = {"cost_model": "data", "spread_pips": None, "slippage_pips": 0., "initial_balance": 1000.,
              "sizing": "fixed", "lots": 1., "risk_pct": None, "entrypoint": "web", "strategy_key": "synthetic",
              "timeframe": "H1", "symbol": "EURUSD", "start": "2018-01-01", "end": "2018-02-01"}


def launch_manual_fixture(root):
    # Only this disposable process and its synthetic CLI are killed by the test.
    with (root / "owner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manager = JobManager(manual_app(root, lock.fileno()), workers=1, cwd=root / "fake-cli", queue_capacity=2)
        job = manager.submit_validated(manual_request(), idempotency_key="manual-request")
        (root / "submitted").write_text(job["id"])
        time.sleep(30)


@pytest.mark.parametrize("has_artifact", [False, True])
def test_killed_owner_reaps_real_child_and_reuses_manual_submission(tmp_path, has_artifact):
    directory = tmp_path / "fake-cli"
    directory.mkdir()
    (directory / "fx.py").write_text("""
import json, os, signal, sys, time
from pathlib import Path
root = Path.cwd().parent
signal.signal(signal.SIGTERM, lambda *_: (root / 'closing').touch())
tag = sys.argv[-1]
if (root / 'finish-first').exists():
    result = Path(os.environ['FX_RUNS_DIR']) / ('synthetic_' + tag)
    result.mkdir(parents=True)
    (result / 'params.json').write_text(json.dumps(dict(PARAMS, tag=tag, run_id=result.name)))
    (result / 'summary.json').write_text('{"n_trades":0,"n_rejects":0}')
    (result / 'trades.json').write_text('[]')
    (result / 'rejects.json').write_text('[]')
(root / 'working').touch()
time.sleep(18)
(root / 'late-write').touch()
""".replace("PARAMS", repr(RUN_PARAMS)))
    if has_artifact:
        (tmp_path / "finish-first").touch()
    proc = multiprocessing.get_context("spawn").Process(target=launch_manual_fixture, args=(tmp_path,))
    proc.start()
    try:
        wait_for(lambda: (tmp_path / "working").exists() and (tmp_path / "submitted").exists())
        proc.kill()
        proc.join(3)
        assert proc.exitcode == -signal.SIGKILL
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        proc.close()
    jid = (tmp_path / "submitted").read_text()
    with (tmp_path / "owner.lock").open("a") as lock:
        wait_for((tmp_path / "closing").exists)
        with pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def take():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                return False
        wait_for(take)
        assert not (tmp_path / "late-write").exists()
        calls = []

        def run(argv, env, cwd, *, on_start):
            calls.append(argv[-1])
            path = Path(env["FX_RUNS_DIR"]) / ("resumed_" + argv[-1])
            path.mkdir()
            (path / "params.json").write_text(json.dumps(dict(RUN_PARAMS, tag=argv[-1])))
            (path / "summary.json").write_text("{}")
            return 0, "", ""

        app = manual_app(tmp_path, lock.fileno())
        for _ in range(2):
            manager = JobManager(app, workers=1, runner=run, queue_capacity=2)
            try:
                job = manager.submit_validated(manual_request(), idempotency_key="manual-request")
                assert (job["id"], job["deduplicated"]) == (jid, True)
                wait_for(lambda: manager.get(jid)["status"] == "done")
                assert len(manager.list()) == 1
                with pytest.raises(ApiError, match="不同回測內容"):
                    manager.submit_validated(dict(manual_request(), balance=3000), idempotency_key="manual-request")
            finally:
                manager.shutdown()
        assert calls == ([] if has_artifact else [f"web-{jid}"])


def test_quiesced_manual_queue_survives_and_failed_save_never_acknowledges(tmp_path, monkeypatch):
    gate = AdmissionGate(tmp_path / "admission")
    gate.close("a" * 16)
    with (tmp_path / "lock").open("a") as lock:
        app = manual_app(tmp_path, lock.fileno())
        manager = JobManager(app, workers=1, queue_capacity=1, runner=lambda *_a, **_k: pytest.fail("closed gate"),
                             worker_slots=ComputePool(settings=_cfg), admission=gate)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(manager, "_save", lambda: (_ for _ in ()).throw(OSError("full")))
                with pytest.raises(ApiError, match="無法保存"):
                    manager.submit_validated(manual_request())
                assert not manager.list()
            job = manager.submit_validated(manual_request())
            assert manager.get(job["id"])["status"] == "queued"
            with pytest.raises(ApiError, match="已滿"):
                manager.submit_validated(dict(manual_request(), slippage=1))
        finally:
            manager.shutdown()
        reader = JobManager(app, workers=0, queue_capacity=1)
        try:
            assert reader.get(job["id"])["status"] == "queued"
            assert reader.submit_validated(manual_request())["id"] == job["id"]
        finally:
            reader.shutdown()


def test_controlled_stop_after_final_files_adopts_the_result(tmp_path):
    published, exit_requested = threading.Event(), threading.Event()
    def run(argv, env, cwd, *, on_start):
        tag = argv[-1]
        path = Path(env["FX_RUNS_DIR"]) / ("finished_" + tag)
        path.mkdir()
        (path / "params.json").write_text(json.dumps(dict(RUN_PARAMS, tag=tag, run_id=path.name)))
        (path / "summary.json").write_text('{"n_trades":0,"n_rejects":0}')
        for name in ("trades", "rejects"):
            (path / (name + ".json")).write_text("[]")
        published.set()
        assert exit_requested.wait(4)
        return -15, "", ""
    with (tmp_path / "lock").open("a") as lock:
        app = manual_app(tmp_path, lock.fileno())
        manager = JobManager(app, workers=1, runner=run)
        try:
            jid = manager.submit_validated(manual_request())["id"]
            assert published.wait(3)
            stopping = threading.Thread(target=manager.shutdown)
            stopping.start()
            wait_for(lambda: manager._stopping)
        finally:
            exit_requested.set()
            manager.shutdown()
        stopping.join()
        assert manager.get(jid)["status"] == "queued"
        restarted = JobManager(app, workers=0)
        try:
            assert restarted.get(jid)["status"] == "done"
            assert restarted._q.empty()
        finally:
            restarted.shutdown()


def test_screen_owner_deduplicates_freeze_and_rechecks_tuning_before_execution(tmp_path):
    directory = add_frozen(tmp_path / "strategies", "candidate")
    gate = AdmissionGate(tmp_path / "admission")
    gate.close("a" * 16)
    with (tmp_path / "lock").open("a") as lock:
        manager = ScreenJobManager(directory.parent, tmp_path / "data", state_dir=tmp_path / "queue",
                                   cwd=tmp_path, owner_fd=lock.fileno(), admission=gate,
                                   runner=lambda *a, **k: pytest.fail("untuned strategy ran"))
        try:
            with pytest.raises(ApiError, match="調優"):
                manager.submit("candidate", 1, "local")
            evidence = mark_tuned(directory)
            job = manager.submit("candidate", 1, "local")
            assert manager.submit("candidate", 1, "local")["id"] == job["id"]
            assert manager.submit_batch([{"code": "candidate", "version": 1}], only_new=True)["jobs"][0]["deduplicated"]
            assert len(manager.listing()["jobs"]) == 1
            evidence.rename(evidence.with_suffix(".missing"))
            gate.release("a" * 16)
            manager.admission_released()
            wait_for(lambda: manager.get("candidate")["state"] == "error")
            assert "調優" in manager.get("candidate")["message"]
        finally:
            manager.shutdown()


def test_formal_review_replays_only_the_same_registered_grid(tmp_path):
    from fx.web.formal_tuning import FormalTuning, IDENTITY
    directory = add_frozen(tmp_path / "strategies", "ambiguous", ambiguous=True)
    commit_strategies(tmp_path)
    enable_two_rounds()
    with (tmp_path / "lock").open("a") as lock:
        server = SimpleNamespace(app=manual_app(tmp_path, lock.fileno()), gen=None,
            _workstation_stop=threading.Event(), _workstation_wake=threading.Event(),
            _admission_closed=False, screen_jobs=SimpleNamespace(auto_enabled=True, get=lambda *_: None))
        formal = FormalTuning(server)
        try:
            formal.scan([directory], [], {})
            detail = formal.detail(directory.name)
            assert detail["reviewable"]
            body = {k: detail[k] for k in IDENTITY}
            body.update(core={"entry_hour": [7, 8, 9]}, non_core_scan={"stop_pips": [20., 30.]},
                        constraints=["entry_hour < stop_pips"])
            initial = formal.review(directory.name, body)
            recovered = FormalTuning(server)
            try:
                assert recovered.review(directory.name, body)["plan"] == initial["plan"]
                with pytest.raises(ApiError):
                    recovered.review(directory.name, {**body, "core": {"entry_hour": [7, 8, 10]}})
                assert len(list((tmp_path / "docs" / "auto-tune").glob("*.json"))) == 1
            finally:
                recovered.close()
        finally:
            formal.close()


@pytest.mark.parametrize(("supervised", "completed", "interruptions", "expected"),
                         [(True, False, 0, "queued"), (True, True, 0, "done"),
                          (False, False, 0, "interrupted"), (True, False, 2, "interrupted")])
def test_running_screen_restores_one_bound_receipt(tmp_path, supervised, completed, interruptions, expected):
    directory = add_frozen(tmp_path / "strategies", "restored")
    mark_tuned(directory)
    gate = AdmissionGate(tmp_path / "admission")
    gate.close("a" * 16)
    state = tmp_path / "queue"
    with (tmp_path / "lock").open("a") as lock:
        def open_queue():
            return ScreenJobManager(directory.parent, tmp_path / "data", state_dir=state, cwd=tmp_path,
                                    owner_fd=lock.fileno(), admission=gate)
        original = open_queue()
        try:
            jid = original.submit("restored", 1, "local")["id"]
        finally:
            original.shutdown()
        path = state / "jobs.json"
        doc = json.loads(path.read_bytes())
        row = doc["jobs"][0]
        row.update(state="running", worker="local", interruptions=interruptions)
        if supervised:
            row["supervised"] = True
        if completed:
            (directory / "篩選記錄.json").write_text(json.dumps({
                k: row[k] for k in ("code", "version", "sheet_sha256", "code_sha256")}))
        path.write_text(json.dumps(doc))
        for _ in range(2):
            current = open_queue()
            try:
                restored = current.get("restored")
                assert restored["id"] == jid and restored["state"] == expected
                if expected == "interrupted":
                    assert restored["automatic_retry_held"]
                assert len(current.listing()["jobs"]) == 1
            finally:
                current.shutdown()


def test_lost_remote_reply_holds_slot_and_memory_across_restart_until_confirmed(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "_CANCEL_DIAGNOSTIC", tmp_path / "cancel.json")
    host = SimpleNamespace(id="test-station", worker_path=lambda s: s)
    tag, workspace, jid = "screen-abc", "jobs/screen-abc-def", "0123456789ab"
    entered, release = threading.Event(), threading.Event()
    calls = []
    def send(cancel):
        entered.set()
        assert release.wait(4)
        return subprocess.CompletedProcess([], 255, "", "lost")
    def cancel():
        calls.append("cancel")
        remote._record_cancel_uncertain(host, tag, workspace, "cancel_confirmed_failed")
        return False
    pool = ComputePool(settings=_cfg, pending_remote=remote.pending_remote_reservations)
    assert pool.acquire(host.id, "screen", job_id=jid)
    thread = threading.Thread(target=remote.run_owned_compute, args=(host, tag, workspace, jid, send, cancel))
    thread.start()
    try:
        assert entered.wait(4)
        assert remote.pending_remote_reservations() == [(host.id, "screen", jid)]
        assert next(row for row in pool.snapshot() if row["id"] == host.id)["burst_count"] == 1
        status = remote.reconcile_cancel_uncertain(load_hosts_fn=lambda: {host.id: host},
                                                   cancel_fn=lambda *a, **k: pytest.fail("live transport cancelled"))
        assert status["skipped"] == [tag]
    finally:
        release.set()
        thread.join(4)
    pool.release(host.id, "screen", job_id=jid)
    assert calls == ["cancel"]
    restarted = ComputePool(settings=_cfg, pending_remote=remote.pending_remote_reservations)
    assert not restarted.acquire(host.id, "optimize")
    assert not restarted.acquire("local", "screen", job_id=jid)
    assert restarted.bursts()[host.id] == ("screen", 1000)
    def reconcile(confirmed):
        return remote.reconcile_cancel_uncertain(load_hosts_fn=lambda: {host.id: host},
            active_tags_fn=lambda: {tag}, cancel_fn=lambda *a, **k: confirmed, remove_fn=lambda *a: None)
    assert reconcile(False)["kept"] == [tag] and not restarted.can_start(host.id, "optimize")
    assert reconcile(True)["cleared"] == [tag] and restarted.can_start(host.id, "optimize")


def test_legacy_cancel_receipt_counts_and_corrupt_receipt_fails_closed(tmp_path, monkeypatch):
    path = tmp_path / "cancel.json"
    monkeypatch.setattr(remote, "_CANCEL_DIAGNOSTIC", path)
    path.write_text(json.dumps({"pending": [{"host_id": "win", "tag": "opt-aa-01", "job_dir": "jobs/opt-aa-stale",
                                          "reason": "cancel_confirmed_failed"}]}))
    pool = ComputePool(settings=_cfg, pending_remote=remote.pending_remote_reservations)
    assert not pool.can_start("win", "screen")
    path.write_text('{"pending":')
    with pytest.raises(ValueError):
        pool.acquire("win", "screen")
    with pytest.raises(ValueError):
        remote._record_cancel_uncertain(SimpleNamespace(id="win"), "opt-new", "jobs/opt-new", "worker_running")
    assert path.read_text() == '{"pending":'


def crash_at_remote_send(path):
    remote._CANCEL_DIAGNOSTIC = path
    host = SimpleNamespace(id="sandbox")
    remote.run_owned_compute(host, "opt-a-01", "jobs/opt-a-01-abcd", "optimize:a",
                             lambda _cancel: os._exit(37), lambda: False)


def test_orphaned_remote_launch_is_charged_until_workspace_stop_proof(tmp_path, monkeypatch):
    path = tmp_path / "cancel.json"
    monkeypatch.setattr(remote, "_CANCEL_DIAGNOSTIC", path)
    proc = multiprocessing.get_context("spawn").Process(target=crash_at_remote_send, args=(path,))
    proc.start()
    try:
        proc.join(8)
        assert proc.exitcode == 37
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        proc.close()
    pool = ComputePool(settings=_cfg, pending_remote=remote.pending_remote_reservations)
    assert not pool.acquire("sandbox", "optimize", job_id="optimize:a")
    host = SimpleNamespace(id="sandbox", worker_path=lambda s: s)
    attempts = []
    def verify(_host, workspace, *_a, **kwargs):
        assert kwargs["prevent_start"]
        attempts.append(workspace)
        return True
    reply = remote.reconcile_cancel_uncertain(load_hosts_fn=lambda: {host.id: host},
        active_tags_fn=lambda: {"opt-a-01"}, cancel_fn=verify, remove_fn=lambda *_: None)
    assert reply["cleared"] == ["opt-a-01"] and attempts == ["jobs/opt-a-01-abcd"]
    assert pool.acquire("sandbox", "optimize", job_id="optimize:a")


def test_optimizer_recovers_guarded_and_pauses_unverified_legacy_cases(tmp_path):
    with (tmp_path / "lock").open("a") as lock:
        manager = JobManager(manual_app(tmp_path, lock.fileno()), workers=0)
        optimizer = Optimizer(manager)
        try:
            for i, supervised in enumerate((True, False)):
                batch = {"id": str(i) * 12, "created": str(i), "status": "running", "strategy": "synthetic",
                         "worker": None, "cases": [{"id": "01", "status": "done"},
                                     {"id": "02", "status": "running", **({"supervised": True} if supervised else {})}]}
                (optimizer.root / batch["id"]).mkdir(parents=True)
                optimizer._write(batch)
            optimizer._requeue_interrupted(crash=True)
            rows = sorted(optimizer._batches(), key=lambda b: b["id"])
            assert [b["status"] for b in rows] == ["queued", "paused"]
            assert all(b["cases"][0]["status"] == "done" for b in rows)
            assert all(b["cases"][1]["status"] == "queued" for b in rows)
            optimizer._requeue_interrupted(crash=True)
            assert all(b["cases"][1]["interruptions"] == 1 for b in optimizer._batches())
        finally:
            optimizer.close()
            manager.shutdown()


def test_prewarm_replays_old_job_id_and_observes_admission(tmp_path, monkeypatch):
    host = SimpleNamespace(id="sandbox", enabled=True, research_enabled=True)
    monkeypatch.setattr(market_prewarm, "load_hosts", lambda *_: {host.id: host})
    monkeypatch.setattr(market_prewarm, "_windows", lambda *_: ())
    monkeypatch.setattr(market_prewarm, "_objects", lambda *_: ([SimpleNamespace(size=3)], {"EURUSD": "r1"}))
    monkeypatch.setattr(market_prewarm, "_source_inventory", lambda *_: ("r1", {}))
    calls = []
    def sync(host, objects, stop, *, progress):
        calls.append(host.id)
        progress(objects[0], True)
    monkeypatch.setattr(market_prewarm, "sync_host", sync)
    gate = AdmissionGate(tmp_path / "admission")
    gate.close("a" * 16)
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"schema": 1, "jobs": [{"id": "aaa", "worker": host.id, "symbols": ["EURUSD"],
                                                      "state": "syncing", "cache_hits": 1, "files_completed": 1}]}))
    with (tmp_path / "lock").open("a") as lock:
        def open_queue():
            return market_prewarm.MarketPrewarm(tmp_path / "data", state_dir=tmp_path,
                                                owner_fd=lock.fileno(), admission=gate)
        manager = open_queue()
        try:
            assert manager.active_jobs()[0]["state"] == "queued" and not calls
            gate.release("a" * 16)
            wait_for(lambda: not manager.active_jobs())
        finally:
            manager.shutdown()
        job, = json.loads(path.read_bytes())["jobs"]
        assert (job["id"], job["state"], job["cache_hits"], job["files_completed"]) == ("aaa", "done", 1, 1)
        restarted = open_queue()
        restarted.shutdown()
        assert calls == [host.id]
