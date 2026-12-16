"""Exercise the production entry point with disposable paths and offline peers."""
from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest

from fx.data import config
from fx.operations.batches import ConsoleBatchScheduler
from fx.shadow import cli, enroll, enrollment_service
from fx.web import research_service, server
from fx.web.projection_pages import loaders
from test_research_service import options, runs, owner, wait  # noqa: F401


def test_production_serve_creates_no_background_workers(monkeypatch, runs):
    make = server.make_server
    seen = []
    def build(port, **kwargs):
        return make(0, runs_dir=runs, **options(runs.parent), **kwargs)
    def inspect(srv):
        seen.append(True)
        assert srv.jobs is None and srv.auto_enroller is None
        assert not srv.batch_scheduler.status()["running"]
        assert isinstance(srv.research, research_service.ResearchClient)
        assert not any(hasattr(srv, attr) for attr in (
            "optimizer", "formal_tuning", "market_prewarm", "compute_pool", "_workstation_thread",
            "_cancel_reconcile_thread"))
    def reject(thread):
        pytest.fail("控制台另啟了 " + thread.name)
    monkeypatch.syspath_prepend(str(config.ROOT / "scripts"))
    monkeypatch.setattr(server, "make_server", build)
    monkeypatch.setattr(server.Server, "serve_forever", inspect)
    monkeypatch.setattr(threading.Thread, "start", reject)
    monkeypatch.setattr(server.signal, "signal", lambda *_: None)
    monkeypatch.setattr("fx.risk.service.PortfolioClient", lambda *_: None)
    server.serve(0)
    assert seen == [True]


def test_console_projects_batch_status_from_research_owner(runs, monkeypatch):
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    monkeypatch.syspath_prepend(str(config.ROOT / "scripts"))
    monkeypatch.setattr(config, "ROOT", runs.parent)
    with server.make_server(0, runs_dir=runs, research_client=True, **options(runs.parent)) as console:
        server.configure_batches(console)
        assert not console.batch_scheduler.status()["running"]
        batches = {"running": True, "last_tick": now.timestamp(), "last_error": None}
        for snapshot, expected in (
            ({"available": True, "batches": batches}, "SCHEDULER_HEARTBEAT_ALIVE"),
            ({"available": False, "state": "stopped"}, "SCHEDULER_UNAVAILABLE"),
            ({"available": True}, "SCHEDULER_UNAVAILABLE"),
        ):
            monkeypatch.setattr(console.research, "snapshot", lambda: snapshot)
            for page in ("overview", "system"):
                panel = loaders(console.app, page, now, server=console)["scheduler"]()
                assert panel["cards"][0]["reason_code"] == expected
                assert panel["last_tick"] == (now.isoformat() if "batches" in snapshot else None)


def test_research_scheduler_reads_local_jobs_without_http(runs, monkeypatch):
    monkeypatch.syspath_prepend(str(config.ROOT / "scripts"))
    import main_batch_coordinator as coordinator
    def reject(*a, **kw):
        pytest.fail("派工服務不應依賴控制台連線")
    from fx.genflow.service import GenerationClient
    monkeypatch.setattr(GenerationClient, "read", lambda _, path, key=None: {"route": path})
    monkeypatch.setattr(GenerationClient, "change", lambda _, path, body: {"route": path, "body": body})
    monkeypatch.setattr(coordinator.urllib.request, "urlopen", reject)
    monkeypatch.setattr(config, "ROOT", runs.parent)
    seen = []
    def tick(scheduler):
        assert scheduler.coordinator.json_request("/api/screen/jobs")["jobs"] == []
        for path in ("/api/gen", "/api/inbox", "/api/inbox/plan"):
            assert scheduler.coordinator.json_request(path)["route"] == path
        assert scheduler.coordinator.json_request("/api/inbox/plan/pause", {"id": "example"}) == {
            "route": "/api/inbox/plan/pause", "body": {"id": "example"}}
        with pytest.raises(ValueError):
            scheduler.coordinator.json_request("/api/operations")
        seen.append(True)
        return {"coordinator": {"state": "no_pending_batches"}}
    monkeypatch.setattr(ConsoleBatchScheduler, "tick_once", tick)
    with owner(runs, batches=True) as client:
        wait(lambda: seen)
        assert client.snapshot()["batches"]["running"]
        assert coordinator.managed_request is not None
    assert coordinator.managed_request is None


def test_enrollment_is_driven_by_shadow_owner_and_survives_restart(runs, monkeypatch):
    root = runs.parent / "shadow"
    scans = []
    monkeypatch.setattr(enrollment_service, "scan_once", lambda path, cfg, view: scans.append(path))
    monkeypatch.setattr(research_service, "snapshot", lambda *_: {"available": False, "detail": "等待派工"})
    enrollment_service.request_scan(root)
    task = enrollment_service.Enrollment(root, runs)
    task.tick()
    assert enrollment_service.status(root)["scan_pending"] and not scans
    monkeypatch.setattr(research_service, "snapshot", lambda *_: {"available": True, "bursts": {}})
    task = enrollment_service.Enrollment(root, runs)
    task.gate.close("g" * 32)
    task.tick()
    assert enrollment_service.status(root)["scan_pending"] and not scans
    task.gate.release("g" * 32)
    assert cli._run(root, object(), once=True, poll_seconds=1, closures={}, delay_s=0, enrollment=task) == 0
    task.tick()
    assert not enrollment_service.status(root)["scan_pending"] and scans == [root]
    enrollment_service.request_scan(root)
    task.tick()
    assert scans == [root, root]


def test_manual_registration_waits_for_same_scan_lock(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    root = tmp_path / "shadow"
    started = threading.Event()
    registered = []
    monkeypatch.setattr(cli, "journal_root", lambda *_: root)
    monkeypatch.setattr(cli, "_add", lambda *_: registered.append(True))

    def add():
        started.set()
        cli.command(SimpleNamespace(shadow_action="add"))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with enroll._scan_lock(root):
            future = pool.submit(add)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                future.result(timeout=.15)
            assert registered == []
        future.result(timeout=3)
    assert registered == [True]


def test_console_only_restart_does_not_pause_running_research(tmp_path, monkeypatch):
    import test_system_manager
    sm = test_system_manager.sm
    monkeypatch.setattr(sm, "service_specs", lambda root: {"console": ("console", [], 8801)})
    monkeypatch.setattr(sm, "_pid", lambda *args: 123)
    monkeypatch.setattr(sm, "_loaded", lambda *args: True)
    monkeypatch.setattr(sm, "_request_quiesce", lambda *args: pytest.fail("打斷其他工作"))
    monkeypatch.setattr(sm, "_remote_pending", lambda *args: [{"reason": "unconfirmed"}])
    monkeypatch.setattr(research_service, "snapshot", lambda *_: {
        "available": True, "batches": {"running": True}, "manager_pid": 123})
    monkeypatch.setattr(sm, "_action_services", lambda *_: [])
    monkeypatch.setattr(sm, "_deps", lambda *_: [])
    monkeypatch.setattr("fx.operations.manager_snapshot.operations_snapshot", lambda *_: {})
    monkeypatch.setattr("fx.operations.lifecycle.set_armed", lambda *_: None)
    calls = []
    monkeypatch.setattr(sm, "_start_one", lambda name, *_: (calls.append("start " + name) or True, "ok"))
    monkeypatch.setattr(sm, "_stop_one", lambda name, *_: (calls.append("stop " + name) or True, "ok"))
    result = sm.manage("restart", "console", tmp_path)
    assert calls == ["stop console", "start console"] and result["ok"]
