"""Real sockets and disposable owners. No worker, market, or real strategy is contacted."""
from __future__ import annotations

import json
import multiprocessing
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from fx.data import config
from fx.operations.admission import AdmissionGate
from fx.web import research_service as service, server
from fx.web.api import ApiError
from test_genflow import _req
from test_web_job_queue import _form


def wait(check):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(.04)
    pytest.fail("未等到研究作業完成交接")


def options(tmp):
    return dict(strategies_dir=tmp / "strategies", data_dir=tmp / "data",
                console_opts={"cache_dir": tmp / "cache", "git_root": tmp, "live_dir": tmp / "live",
                              "bridge_state": tmp / "bridge.json", "holdout_log": tmp / "holdout",
                              "validation_log": tmp / "validation"})


@pytest.fixture
def runs(tmp_path, monkeypatch):
    from fx.web import optimize_remote
    monkeypatch.setattr(optimize_remote, "_CANCEL_DIAGNOSTIC", tmp_path / "cancel.json")
    monkeypatch.setattr(server.Server, "_configured_workers", staticmethod(lambda: {}))
    monkeypatch.setattr(server.Server, "_pool_shadow", staticmethod(lambda: ([], {}, {})))
    monkeypatch.setattr("fx.shadow.hosts.load_hosts", lambda *_: {})
    monkeypatch.setattr("fx.shadow.workstations.Workstations._probe",
                        lambda *_a, **_kw: pytest.fail("不允許探測工作站"))
    (tmp_path / "strategies").mkdir()
    return tmp_path / "runs"


@contextmanager
def owner(runs, **overrides):
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(service.run, runs, stop, **options(runs.parent), **overrides)
        def ready():
            if worker.done():
                worker.result()
            return service.snapshot(runs)["available"]
        try:
            wait(ready)
            yield service.ResearchClient(runs)
        finally:
            stop.set()
            worker.result(timeout=20)
    assert service.snapshot(runs)["state"] == "stopped"


@contextmanager
def console(runs):
    srv = server.make_server(0, runs_dir=runs, research_client=True, token="test", **options(runs.parent))
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": .05})
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()


def test_manual_job_survives_two_console_processes_and_an_unacknowledged_post(runs):
    calls = []
    release = threading.Event()

    def runner(argv, *_a, **_kw):
        calls.append(argv)
        release.wait(15)
        return 1, "", "synthetic"

    with owner(runs, runner=runner) as client:
        try:
            with console(runs) as first:
                assert isinstance(first.screen_jobs, service.ResearchClient) and first.jobs is None
                view = _req(first, "GET", "/api/jobs")[1]
                headers = {"X-FX-Token": "test", "X-Research-Request": uuid.uuid4().hex,
                           "X-Research-Version": view["research_version"]}
                assert _req(first, "POST", "/api/jobs", _form())[0] == 403
                status, job = _req(first, "POST", "/api/jobs", _form(), headers)
                assert status == 202, job
                wait(lambda: calls)
            with pytest.raises(RuntimeError, match="已有研究派工"):
                service.run(runs, threading.Event(), **options(runs.parent))
            with console(runs) as second:
                assert _req(second, "GET", "/api/jobs/" + job["id"])[1]["status"] == "running"
                assert _req(second, "POST", "/api/jobs", _form(), headers)[1]["id"] == job["id"]
                assert _req(second, "POST", "/api/jobs", _form(.2), headers)[0] == 409
                headers["X-Research-Request"] = uuid.uuid4().hex
                assert _req(second, "POST", "/api/jobs", _form(), headers)[0] == 409
                assert client.request("GET", "/api/jobs")[1]["jobs"][0]["id"] == job["id"]
        finally:
            release.set()
        wait(lambda: client.request("GET", "/api/jobs/" + job["id"])[1]["status"] == "failed")
        assert len(calls) == 1


def test_offline_console_never_recovers_and_old_views_cannot_mutate_new_owner(runs):
    with console(runs) as web:
        assert _req(web, "GET", "/api/jobs")[0] == 503
        assert not (runs / "_research").exists() and not (runs / "_screen").exists()
        with owner(runs) as client:
            old = client.request("GET", "/api/screen/auto-dispatch")[1]["research_version"]
            assert _req(web, "GET", "/api/screen/jobs")[0] == 200
            assert _req(web, "GET", "/api/screen")[0] == 200
        with owner(runs) as client:
            with pytest.raises(ApiError, match="變更"):
                client.request("POST", "/api/screen/auto-dispatch", body={"enabled": True}, expected=old)
            assert client.request("GET", "/api/screen/auto-dispatch")[1]["enabled"] is False
            with pytest.raises(ApiError) as exc:
                client.request("POST", "/api/jobs", body=_form(), expected="not-a-version")
            assert exc.value.status == 409
            with pytest.raises(ApiError) as exc:
                client.request("GET", "/api/operations")
            assert exc.value.status == 404


def test_research_gate_denies_new_work_even_when_http_is_absent(runs):
    with owner(runs) as client:
        gate = AdmissionGate(runs / "_operations")
        token = "g" * 32
        gate.close(token)
        try:
            with pytest.raises(ApiError) as exc:
                client.request("POST", "/api/jobs", body=_form())
            assert exc.value.status == 409 and client.request("GET", "/api/jobs")[1]["jobs"] == []
            assert client.request("POST", "/api/screen/auto-dispatch", body={"enabled": False})[0] == 200
        finally:
            gate.release(token)


def test_research_only_maintenance_keeps_shadow_and_generation_admitted(runs):
    root = runs / "_operations"
    with owner(runs, runner=lambda *_a, **_k: (1, "", "synthetic")) as client:
        local = AdmissionGate(root / "research")
        local.close("r" * 32)
        try:
            with AdmissionGate(root).work_lease("shadow-tick:test"):
                with pytest.raises(ApiError) as exc:
                    client.request("POST", "/api/jobs", body=_form())
                assert exc.value.status == 409
            wait(lambda: client.snapshot().get("research_paused") is True)
            assert not client.request("GET", "/api/jobs")[1]["jobs"]
            with AdmissionGate(root).work_lease("generation"):
                assert AdmissionGate(root).is_open()
        finally:
            local.release("r" * 32)
        wait(lambda: client.snapshot().get("research_paused") is False)
        assert client.request("POST", "/api/jobs", body=_form())[0] == 202


def test_research_lease_must_drain_at_either_gate(tmp_path):
    from fx.operations.admission import ResearchAdmissionGate
    gate = ResearchAdmissionGate(tmp_path)
    for other in (AdmissionGate(tmp_path), AdmissionGate(tmp_path / "research")):
        with gate.work_lease("dispatch"):
            with pytest.raises(RuntimeError, match="draining"):
                other.close("q" * 32, timeout=0)
            assert not gate.is_open() and gate.status()["closed"]
        assert other.close("q" * 32, timeout=0)["drained"]
        other.release("q" * 32)
        assert gate.is_open()


def test_research_drain_includes_an_already_accepted_manual_install(runs, monkeypatch):
    from fx.shadow.workstations import Workstations
    original = Workstations.__init__
    instances = []

    def simulated_install(workers):
        original(workers)
        workers._deployments["fixture"] = {"state": "installing"}
        instances.append(workers)

    monkeypatch.setattr(Workstations, "__init__", simulated_install)
    with owner(runs) as client:
        assert {"kind": "deployment", "worker": "fixture", "state": "installing"} in client.snapshot()["active"]
        with instances[-1]._lock:
            instances[-1]._deployments["fixture"] = {"state": "installed"}
        wait(lambda: not client.snapshot()["active"])


def _crash_in_runner(runs):
    from fx.web import optimize_remote
    server.Server._configured_workers = staticmethod(lambda: {})
    server.Server._pool_shadow = staticmethod(lambda: ([], {}, {}))
    optimize_remote._CANCEL_DIAGNOSTIC = runs.parent / "cancel.json"
    def crash(*args, **kwargs):
        (runs / "started").touch()
        os._exit(42)
    service.run(runs, threading.Event(), **options(runs.parent), runner=crash)


def test_killed_owner_recovers_durable_backtest_once(runs):
    process = multiprocessing.get_context("spawn").Process(target=_crash_in_runner, args=(runs,))
    process.start()
    address = None
    try:
        wait(lambda: service.snapshot(runs)["available"])
        address = service._address(service.snapshot(runs)["owner"])
        client = service.ResearchClient(runs)
        try:
            client.request("POST", "/api/jobs", body=_form(), key="crash")
        except ApiError as exc:
            assert exc.status == 503
        process.join(15)
        assert process.exitcode == 42 and (runs / "started").exists()
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()
        if address is not None:
            address.unlink(missing_ok=True)
            address.parent.rmdir()
    calls = []
    def runner(*args, **kwargs):
        calls.append(True)
        return 1, "", "synthetic"
    for _ in range(2):
        with owner(runs, runner=runner) as client:
            wait(lambda: client.request("GET", "/api/jobs")[1]["jobs"][0]["status"] == "failed")
    assert calls == [True]


def test_crashed_owner_cannot_become_available_while_successor_acquires_lock(runs, monkeypatch):
    import fcntl
    import stat
    directory = runs / "_research"
    with owner(runs) as client:
        prior = client.snapshot()
    # A hard exit leaves a fresh running snapshot and the former ID on disk.
    (directory / "status.json").write_text(json.dumps(prior))
    original = fcntl.flock
    seen = []

    def observe_before_rewrite(stream, operation):
        original(stream, operation)
        fd = stream if isinstance(stream, int) else stream.fileno()
        if operation & fcntl.LOCK_EX and stat.S_ISREG(os.fstat(fd).st_mode):
            seen.append(service.snapshot(runs)["available"])

    monkeypatch.setattr(fcntl, "flock", observe_before_rewrite)
    with service.ownership(directory, uuid.uuid4().hex, "busy"):
        assert seen == [False]
        assert service.snapshot(runs)["state"] == "starting"


def test_heartbeat_requires_fresh_valid_owner(runs):
    root = runs / "_research"
    identity = uuid.uuid4().hex
    with service.ownership(root, identity, "busy"):
        assert service.snapshot(runs)["state"] == "starting"
        (root / "status.json").write_text(json.dumps(
            {"owner": identity, "state": "running", "updated_at": time.time() - service.STALE - 1}))
        assert service.snapshot(runs)["state"] == "stale"
        (root / "status.json").write_text("{")
        assert service.snapshot(runs)["state"] == "unavailable"


def test_offline_catalog_is_still_readable_but_commands_cannot_create_work(runs):
    with console(runs) as web:
        status, body = _req(web, "GET", "/api/screen")
        assert status == 200 and body["research_unavailable"]
        assert _req(web, "POST", "/api/jobs", _form(), {"X-FX-Token": "test"})[0] == 503
        assert not (runs / "_research").exists()


def test_corrupt_remote_reservations_block_drain_without_killing_owner(runs, monkeypatch):
    from fx.compute_pool import ComputePool
    def unreadable(self):
        raise ValueError("synthetic")
    monkeypatch.setattr(ComputePool, "bursts", unreadable)
    with owner(runs) as client:
        view = client.snapshot()
        assert view["bursts"] is None and {"kind": "remote", "state": "read_error"} in view["active"]
        assert client.request("GET", "/api/jobs")[0] == 200
