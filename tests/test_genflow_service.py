"""Exercise the real local socket, fake provider and disposable HTTP consoles."""
import json
import threading
import time
from contextlib import contextmanager

import pytest

from fx.data import config
from fx.genflow import service, state
from fx.genflow.flow import FlowError
from fx.genflow.service import PLAN, GenerationClient, service_status
from fx.web.server import make_server
from test_genflow import Env, _req
from test_inbox_ingest import _packet_text


def wait_for(predicate):
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.05)
    pytest.fail("未等到預期狀態")


@pytest.fixture
def sample(tmp_path):
    e = Env(tmp_path, git_commit=False)
    e.flow.shutdown()
    e.plan({"sheet": [{"sleep": 60}]})
    return e


def options(e):
    return dict(runs_dir=e.tmp / "runs", inbox_dir=e.tmp / "inbox", plan_path=e.tmp / "plan.json",
                flow_options=dict(cfg=e.cfg, tools=e.tools, symbols=config.symbols(), data_dir=e.tmp / "data",
                                  ws_root=e.tmp / "ws"))


@contextmanager
def owner(e):
    stop = threading.Event()
    worker = threading.Thread(target=service.run, args=(e.root, stop), kwargs=options(e), daemon=True)
    worker.start()
    try:
        wait_for(lambda: service_status(e.root)["available"])
        yield GenerationClient(e.root, e.cfg)
    finally:
        stop.set()
        worker.join(20)
        assert not worker.is_alive()
        assert service_status(e.root)["state"] == "stopped"


@contextmanager
def console(e):
    srv = make_server(0, runs_dir=e.tmp / "runs", data_dir=e.tmp / "data", registry={},
                      strategies_dir=e.root, symbols=config.symbols(), token="test")
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        srv.jobs.shutdown()
        thread.join()


def post(web, path, expected, **body):
    return _req(web, "POST", path, {**body, "expected": expected}, {"X-FX-Token": "test"})


def test_console_restart_during_provider_call_does_not_recover_or_relaunch(sample):
    e = sample
    with owner(e) as client:
        with console(e) as web:
            assert isinstance(web.gen, GenerationClient)
            status, view = _req(web, "GET", "/api/gen")
            assert status == 200 and view["generation_service"]["available"]
            items = [{"filename": "alpha.md", "code": "alpha", "text": "# 範例\n快線上穿慢線做多。"}]
            assert post(web, "/api/gen/import", view["expected"], items=items)[0] == 200
            old = _req(web, "GET", "/api/gen")[1]["expected"]
            repair = _req(web, "GET", "/api/gen/alpha/repair")[1]
            assert repair["expected"]["tasks"] == old["tasks"]
            assert post(web, "/api/gen/start", None, codes=["alpha"])[0] == 409
            assert post(web, "/api/gen/start", old, codes=["alpha"])[0] == 200
            wait_for(lambda: e.calls("sheet"))
        with pytest.raises(RuntimeError, match="已有"):
            service.run(e.root, threading.Event(), **options(e))
        with console(e) as new:
            assert _req(new, "GET", "/api/gen/alpha")[1]["state"] == "running"
            assert new.console.gen_summary(with_tasks=False)["running"] == 1
            projected = client.projection()["tasks"][0]
            assert projected["state"] == "running" and projected["running_step"] == "sheet"
            assert projected["started_at"]
            assert post(new, "/api/gen/alpha/repair", repair["expected"], revision=repair["revision"],
                        file="sheet", text="過期內容")[0] == 409
            assert post(new, "/api/gen/cancel", old, codes=["alpha"])[0] == 409
            assert state.read(e.root / "alpha")["state"] == "running"
            live = client.list()["expected"]
            assert live["tasks"]["alpha"]["step"] == "sheet"
            assert post(new, "/api/gen/cancel", live, codes=["alpha"])[0] == 200
            wait_for(lambda: not client.list()["queue"]["running"])
            assert len(e.calls()) == 1


def test_plan_compare_and_act_across_console_restart(sample):
    e = sample
    inbox = e.tmp / "inbox"
    inbox.mkdir()
    (inbox / "a.md").write_text(_packet_text())
    with owner(e) as client:
        with console(e) as web:
            before = client.read(PLAN)["expected"]
            assert post(web, "/api/inbox/scan", before)[0] == 200
            listing = _req(web, "GET", "/api/inbox")[1]
            code, result = post(web, PLAN, listing["expected"], keys=[listing["ideas"][0]["key"]],
                                settings={"parallel": 1, "auto_freeze": False})
            assert code == 200 and result["plan"]["id"]
            wait_for(lambda: e.calls("sheet"))
        with console(e) as new:
            current = _req(new, "GET", PLAN)[1]
            assert current["plan"]["id"] == result["plan"]["id"]
            assert post(new, PLAN + "/pause", before)[0] == 409
            assert post(new, PLAN + "/pause", current["expected"])[0] == 200
            assert post(new, PLAN + "/cancel", current["expected"])[0] == 409
            assert client.native_plan()["state"] == "paused"
            available, plan = client.plan_for_resume()
            assert available and plan["state"] == "paused" and plan["id"] == result["plan"]["id"]
            client.native_action("resume", result["plan"]["id"])
            assert client.native_plan()["state"] == "running"
            assert post(new, PLAN + "/cancel", current["expected"])[0] == 409
            assert post(new, PLAN + "/cancel", client.read(PLAN)["expected"])[0] == 200
    assert client.plan_for_resume() == (False, None)  # Never act on the last cached plan.


def test_read_only_when_missing_stopped_stale_or_generation_owner_changed(sample):
    e = sample
    with console(e) as web:
        view = _req(web, "GET", "/api/gen")[1]
        assert view["generation_service"]["state"] == "missing" and view["expected"] is None
        assert not (e.root / ".genflow-service").exists()
        assert post(web, "/api/gen/resume", {})[0] == 503
        with owner(e):
            expected = web.gen.list()["expected"]
            assert expected["owner"]
        assert web.gen.list()["expected"] is None
        assert web.gen.plan_for_resume() == (False, None)
        assert web.gen.projection()["tasks"] == []
        assert post(web, "/api/gen/resume", expected)[0] == 503
        directory = service._directory(e.root)
        with service._ownership(directory, expected["owner"]):
            path = directory / "status.json"
            path.write_text(json.dumps({"owner": expected["owner"], "state": "running", "updated_at": 1}))
            assert web.gen.health()["state"] == "stale"
            assert post(web, "/api/gen/resume", expected)[0] == 503
        with owner(e):
            assert post(web, "/api/gen/resume", expected)[0] == 409
            web.admission_gate.close("a" * 16)
            with pytest.raises(FlowError) as ex:
                web.gen.change("/api/inbox/scan", {"expected": web.gen.summary()["expected"]})
            assert ex.value.status == 409
            web.admission_gate.release("a" * 16)


def test_assistant_passes_only_selected_revision_without_sending_it_to_model():
    from types import SimpleNamespace
    from fx.web import core_assistant as assistant

    expected = {"owner": "current", "tasks": {"a": {"state": "running"}, "b": {"state": "queued"}}}
    generation = {"expected": expected, "generation_service": {"available": True},
                  "tasks": [{"code": "a", "state": "running"}]}
    handler = SimpleNamespace(server=SimpleNamespace(portfolio_monitor=None, inbox=SimpleNamespace(
        summary=lambda: generation)), _api=lambda _, route, query: (200, generation if route == "/api/gen" else {}))
    status, context = assistant.telemetry(handler, "取消生成任務 a")
    assert "expected" not in json.dumps(status)
    proposal = assistant._proposal("gen_cancel", "a", "", handler, context, "")
    assert proposal["body"]["expected"] == {"owner": "current", "tasks": {"a": {"state": "running"}}}
    generation["expected"] = None
    _, offline = assistant.telemetry(handler, "取消生成任務 a")
    with pytest.raises(ValueError):
        assistant._proposal("gen_cancel", "a", "", handler, offline, "")


def test_service_stop_in_provider_call_leaves_one_attempt_for_review(sample):
    e = sample
    with owner(e) as client:
        client.change("/api/gen/import", {"expected": client.list()["expected"],
                      "items": [{"filename": "beta.md", "code": "beta", "text": "# 範例\n快線上穿慢線做多。"}]})
        client.change("/api/gen/start", {"expected": client.list()["expected"], "codes": ["beta"]})
        wait_for(lambda: e.calls("sheet"))
    with owner(e) as recovered:
        task = recovered.read("/api/gen/beta")
        assert task["state"] == "interrupted" and task["recovery_hold"]
        assert recovered.status_snapshot()["tasks"][0]["recovery_hold"]
        assert not recovered.is_active("beta")
        assert len(e.calls()) == 1


def test_automatic_screen_keeps_active_work_reserved_when_service_is_offline(tmp_path):
    client = GenerationClient(tmp_path)
    d = tmp_path / "alpha"
    d.mkdir()
    assert not client.is_active(d.name)
    for raw in ("{", '{"state":"queued"}', '{"state":"running"}', '{"state":"interrupted"}'):
        (d / state.STATE_NAME).write_text(raw)
        assert client.is_active(d.name)
    (d / state.STATE_NAME).write_text('{"state":"frozen"}')
    assert not client.is_active(d.name)
