from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fx.web.projection_pages import generation_list_rows, generation_task_rows, loaders
from fx.web.projection_status import status_card


def _app(tmp_path):
    strategies = tmp_path / "strategies"
    data = tmp_path / "data"
    strategies.mkdir()
    data.mkdir()
    return SimpleNamespace(strategies_dir=strategies, data_dir=data)


def test_loaders_only_return_named_panels_for_page(tmp_path):
    app = _app(tmp_path)
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    assert set(loaders(app, "gen", now)) == {"gen"}
    assert set(loaders(app, "screen", now)) == {"screen", "pregate", "screen_jobs", "batches"}
    assert set(loaders(app, "overview", now)) == {"gen", "screen", "pregate", "scheduler"}
    assert set(loaders(app, "system", now)) == {"scheduler", "work", "batches"}


def test_generation_list_checks_live_progress_without_reviving_archived_jobs():
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    rows = [
        {"code": "old", "state": "running", "updated": "2026-12-20T10:00:00Z"},
        {"code": "missing", "state": "queued", "updated": None},
        {"code": "future", "state": "running", "updated": "2026-12-23T00:00:00Z"},
        {"code": "unrecognized", "state": "new-status"},
        {"code": "absent"},
        {"code": "boundary", "state": "queued", "updated": "2026-12-21T00:00:00Z"},
        {"code": "current", "state": "running", "updated": now.isoformat()},
        *({"code": state, "state": state} for state in
          ("cancelled", "frozen", "superseded", "skipped", "eliminated", "zero_trades", "imported")),
    ]
    annotated = generation_list_rows(rows, now.timestamp())
    assert [r["code"] for r in annotated if r.get("report_issue")] == ["old", "missing", "future", "unrecognized", "absent"]
    assert "過期" in annotated[0]["report_issue"] and "時鐘" in annotated[2]["report_issue"]
    assert all("report_issue" not in row for row in rows)


def test_generation_task_unknown_state_label_is_not_raw_enum(tmp_path):
    from fx.genflow.state import STATE_NAME
    from fx.web.projection_pages import _task_rows

    app = _app(tmp_path)
    task = Path(app.strategies_dir) / "future_task"
    task.mkdir()
    (task / STATE_NAME).write_text(json.dumps({"state": "future_state"}), encoding="utf-8")

    row = _task_rows(app)[0]
    assert row["state"] == "future_state"
    assert row["state_label"] == "未知"


def test_generation_projections_show_owner_states_and_running_times(tmp_path, monkeypatch):
    from fx.data import config
    from fx.genflow.flow import Flow, GenConfig

    monkeypatch.setattr(config, "ROOT", tmp_path)
    app = _app(tmp_path)
    root = tmp_path / "owner"
    flow = Flow(root, cfg=GenConfig(ai_autopilot=True), symbols={}, tools=object(),
                log_root=tmp_path / "logs", start_workers=False)
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    started = "2026-12-15T23:59:00+00:00"
    for code, fields in (
        ("working", {"state": "running", "running_step": "verify"}),
        ("waiting", {"state": "awaiting_ruling", "ruling_mode": "ai"}),
        ("interrupted", {"state": "interrupted", "recovery_hold": True}),
    ):
        task = root / code
        task.mkdir(parents=True)
        (task / "流程狀態.json").write_text(json.dumps({**fields, "updated": now.isoformat()}), encoding="utf-8")
    flow._running["working"] = {"step": "verify", "since": started, "phase": "verify_prepare"}
    assert flow._row(root / "waiting")["state_label"].startswith("AI 自動處理中")
    health = {"state": "running", "available": True}

    def projection():
        return {"tasks": generation_task_rows(root, flow), "generation_service": health}

    server = SimpleNamespace(gen=SimpleNamespace(projection=projection))
    for page in ("gen", "overview"):
        panel = loaders(app, page, now, server)["gen"]()
        cards = {card["code"]: card for card in panel["cards"]}
        assert cards["waiting"]["reason_code"] == "GEN_AI_PENDING"
        assert "AI 自動處理中" in cards["waiting"]["state_label"]
        assert cards["interrupted"]["state_label"] == "中斷待核實"
        assert (panel["summary"]["running"], panel["summary"]["awaiting_human"], panel["summary"]["needs_you"]) == (1, 0, 1)
    work = loaders(app, "system", now, server)["work"]()
    running, = work["current"]
    assert (running["code"], running["started_at"], running["current_phase"]) == ("working", started, "verify_prepare")


def test_unavailable_generation_projections_drop_old_running_rows(tmp_path):
    app = _app(tmp_path)
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    for state, detail in (("stopped", "策略生成與收件服務已停止"), ("stale", "策略生成與收件服務的狀態已過期")):
        health = {"state": state, "available": False, "detail": detail}
        last = {"tasks": [{"code": "old", "state": "running"}], "generation_service": health}
        server = SimpleNamespace(gen=SimpleNamespace(projection=lambda: last))
        for page in ("gen", "overview"):
            panel = loaders(app, page, now, server)["gen"]()
            assert panel["tasks"] == [] and "summary" not in panel
            assert panel["generation_service"] == health
            assert panel["cards"][0]["next_action"] == detail
        work = loaders(app, "system", now, server)["work"]()
        assert work["current"] == []
        assert work["source_errors"]["generation"]["message"] == detail
        assert work["cards"][0]["reason_code"] != "WORK_IDLE"


def test_pregate_missing_or_incomplete_estimate_is_explicitly_unknown(tmp_path):
    app = _app(tmp_path)
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    value = loaders(app, "screen", now)["pregate"]()
    card = value["cards"][0]
    assert card["state"] == "unknown"
    assert card["reason_code"] == "PREGATE_INSUFFICIENT_DATA"
    assert card["display_message"] == "無法估算"

    report_dir = Path(app.data_dir) / "screen_pregate"
    report_dir.mkdir()
    (report_dir / "alpha.json").write_text(json.dumps({
        "code": "alpha", "time": "2026-11-27T00:00:00+00:00", "mode": "enforce", "status": "unknown"
    }), encoding="utf-8")
    card = loaders(app, "screen", now)["pregate"]()["cards"][0]
    assert card["reason_code"] == "PREGATE_INSUFFICIENT_DATA"
    assert card["display_message"] == "無法估算"


def test_pregate_complete_estimate_projects_threshold_and_stale_state(tmp_path):
    app = _app(tmp_path)
    strategy = Path(app.strategies_dir) / "alpha"
    strategy.mkdir()
    (strategy / "凍結.json").write_text(json.dumps({"current": {
        "version": 2, "code_sha256": "code-hash", "sheet_sha256": "sheet-hash"
    }}), encoding="utf-8")
    report_dir = Path(app.data_dir) / "screen_pregate"
    report_dir.mkdir()
    (report_dir / "alpha.json").write_text(json.dumps({
        "code": "alpha", "time": "2026-11-26T23:59:00+00:00", "mode": "report", "status": "pass",
        "version": 2, "code_sha256": "code-hash", "sheet_sha256": "sheet-hash",
        "projected_tune_trades": 12.0, "threshold": 8.0,
    }), encoding="utf-8")
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    panel = loaders(app, "screen", now)["pregate"]()
    card = panel["cards"][0]
    assert card["state"] == "normal"
    assert card["reason_code"] == "PREGATE_FREQUENCY_ESTIMATED"
    assert card["projected_tune_trades"] == 12.0
    assert card["threshold"] == 8.0


def test_scheduler_thread_without_fresh_heartbeat_is_not_alive(tmp_path):
    app = _app(tmp_path)
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    server = SimpleNamespace(batch_scheduler=SimpleNamespace(status=lambda: {
        "running": True, "last_tick": "2026-11-26T23:00:00+00:00", "last_error": None,
    }))
    scheduler = loaders(app, "system", now, server=server)["scheduler"]()
    assert scheduler["thread_alive"] is True
    assert scheduler["heartbeat_alive"] is False
    assert scheduler["running"] is False
    assert scheduler["cards"][0]["state"] == "stale"


def test_fresh_scheduler_heartbeat_is_alive_only_with_fresh_tick(tmp_path):
    app = _app(tmp_path)
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    server = SimpleNamespace(batch_scheduler=SimpleNamespace(status=lambda: {
        "running": True, "last_tick": "2026-11-26T23:59:00+00:00", "last_error": None,
    }))
    scheduler = loaders(app, "system", now, server=server)["scheduler"]()
    assert scheduler["heartbeat_alive"] is True
    assert scheduler["cards"][0]["state"] == "normal"

    failed = SimpleNamespace(batch_scheduler=SimpleNamespace(status=lambda: {
        "running": True, "last_tick": "2026-11-26T23:59:00+00:00", "last_error": "tick failed",
    }))
    result = loaders(app, "system", now, server=failed)["scheduler"]()
    assert result["heartbeat_alive"] is False
    assert result["cards"][0]["state"] == "fault"
    assert result["cards"][0]["reason_code"] == "SCHEDULER_TICK_FAILED"


def test_work_uses_actual_runtime_and_finished_timestamps(tmp_path):
    app = _app(tmp_path)
    task = Path(app.strategies_dir) / "alpha"
    task.mkdir()
    (task / "流程狀態.json").write_text(json.dumps({
        "title": "Alpha title", "state": "frozen", "updated": "2026-11-26T23:58:00+00:00",
        "steps": [{"step": "freeze", "started": "2026-11-26T23:57:00+00:00",
                   "finished": "2026-11-26T23:58:00+00:00"}],
    }), encoding="utf-8")
    active_task = Path(app.strategies_dir) / "beta"
    active_task.mkdir()
    (active_task / "流程狀態.json").write_text(json.dumps({
        "title": "Beta title", "state": "running", "running_step": "impl",
        "updated": "2026-11-27T00:00:00+00:00", "steps": [],
    }), encoding="utf-8")

    class ScreenJobs:
        def listing(self):
            return {"jobs": [
                {"id": "123456789abc", "code": "gamma", "state": "running",
                 "created": "2026-11-26T23:59:00+00:00", "started": "2026-11-27T00:00:00+00:00",
                 "updated": "2026-11-27T00:00:00+00:00"},
                {"id": "abcdef123456", "code": "delta", "state": "passed",
                 "started": "2026-11-26T22:00:00+00:00", "finished": "2026-11-26T22:01:00+00:00",
                 "updated": "2026-11-26T22:01:00+00:00"},
            ]}

    import threading
    gen = SimpleNamespace(_lock=threading.RLock(), _running={
        "beta": {"step": "impl", "since": "2026-11-26T23:59:30+00:00", "phase": "implement"},
    })
    server = SimpleNamespace(gen=gen, screen_jobs=ScreenJobs())
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    work = loaders(app, "system", now, server=server)["work"]()
    assert {row["code"] for row in work["current"]} == {"beta", "gamma"}
    beta = next(row for row in work["current"] if row["code"] == "beta")
    assert beta["started_at"] == "2026-11-26T23:59:30+00:00"
    assert beta["current_phase"] == "implement"
    alpha = next(row for row in work["last_completed"] if row.get("code") == "alpha")
    assert alpha["finished_at"] == "2026-11-26T23:58:00+00:00"
    screen_done = next(row for row in work["last_completed"] if row.get("code") == "delta")
    assert screen_done["finished_at"] == "2026-11-26T22:01:00+00:00"


def test_status_card_fresh_stale_and_missing_timestamps():
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    fresh = status_card("source", state="normal", reason_code="SOURCE_OK", next_action="none",
                        at="2026-11-26T23:59:00+00:00", now=now, stale_after=120)
    stale = status_card("source", state="normal", reason_code="SOURCE_OK", next_action="none",
                        at="2026-11-26T23:00:00+00:00", now=now, stale_after=120,
                        stale_reason="SOURCE_HEARTBEAT_STALE")
    missing = status_card("source", state="normal", reason_code="SOURCE_OK", next_action="none",
                          now=now, missing_reason="SOURCE_TIMESTAMP_MISSING")
    assert fresh["state"] == "normal" and fresh["reason_code"] == "SOURCE_OK"
    assert fresh["stale"] is False
    assert fresh["as_of"] == "2026-11-26T23:59:00+00:00"
    assert fresh["owner"] == "系統"
    assert stale["state"] == "stale" and stale["reason_code"] == "SOURCE_HEARTBEAT_STALE"
    assert stale["stale"] is True
    assert stale["as_of"] == "2026-11-26T23:00:00+00:00"
    assert stale["owner"] == "系統"
    assert missing["state"] == "unknown" and missing["reason_code"] == "SOURCE_TIMESTAMP_MISSING"
    assert missing["stale"] is False
    assert missing["as_of"] is None
    assert missing["owner"] == "待前置"


def test_waiting_human_is_separate_from_generation_fault(tmp_path):
    app = _app(tmp_path)
    task = Path(app.strategies_dir) / "alpha"
    task.mkdir()
    (task / "流程狀態.json").write_text(json.dumps({
        "title": "Alpha", "state": "awaiting_ruling", "updated": "2026-11-27T00:00:00+00:00",
    }), encoding="utf-8")
    task = Path(app.strategies_dir) / "beta"
    task.mkdir()
    (task / "流程狀態.json").write_text(json.dumps({
        "title": "Beta", "state": "error", "updated": "2026-11-27T00:00:00+00:00",
    }), encoding="utf-8")
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    panel = loaders(app, "gen", now)["gen"]()
    by_code = {card["code"]: card for card in panel["cards"]}
    assert by_code["alpha"]["state"] == "action_required"
    assert by_code["alpha"]["reason_code"] == "GEN_AWAITING_HUMAN"
    assert by_code["beta"]["state"] == "fault"


def test_get_projection_isolates_panel_error_and_preserves_others(tmp_path, monkeypatch):
    from fx.web import projection_pages
    from fx.web.projection import get_projection

    app = _app(tmp_path)
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    monkeypatch.setattr(projection_pages, "_screen_rows", lambda app: (_ for _ in ()).throw(OSError("screen source")))
    status, response = get_projection(app, "overview", now=now)
    assert status == 200
    assert response["panels"]["gen"]["summary"]["total"] == 0
    assert response["panels"]["screen"]["error"]["reason_code"] == "PROJECTION_SOURCE_ERROR"


def test_screen_old_current_version_record_stays_current(tmp_path, monkeypatch):
    from fx.web import projection_pages

    app = _app(tmp_path)
    monkeypatch.setattr(projection_pages, "_screen_rows", lambda app: [{
        "code": "alpha", "record_state": "current", "screened_at": "2026-11-01T00:00:00+00:00",
        "passed": False, "gate_results": {"1": {"status": "fail"}},
    }])
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    screen = loaders(app, "screen", now)["screen"]()
    assert screen["summary"]["current"] == 1
    assert screen["summary"]["historical"] == 0
    assert screen["summary"]["failed"] == 1
    assert screen["cards"][0]["state"] == "normal"


def test_screen_summary_counts_version_bound_archive_once(tmp_path, monkeypatch):
    from fx.web import projection_pages

    monkeypatch.setattr(projection_pages, "_screen_rows", lambda app: [
        {"code": "old_winner", "record_state": "none",
         "archived": {"screened_at": "2026-11-01T00:00:00+00:00", "passed": True}},
        {"code": "fresh", "record_state": "none"}])
    result = loaders(_app(tmp_path), "screen", datetime(2026, 11, 27, tzinfo=timezone.utc))["screen"]()
    assert result["summary"] == {"current": 0, "passed": 0, "failed": 0, "historical": 1, "not_screened": 1}
    assert result["cards"][0]["reason_code"] == "SCREEN_ARCHIVED_RESULTS"


def test_gen_summary_excludes_stale_tasks_but_keeps_total(tmp_path):
    app = _app(tmp_path)
    for code, updated in (("old", "2026-11-25T00:00:00+00:00"),
                          ("fresh", "2026-11-27T00:00:00+00:00")):
        task = Path(app.strategies_dir) / code
        task.mkdir()
        (task / "流程狀態.json").write_text(json.dumps({
            "title": code, "state": "running", "running_step": "impl", "updated": updated,
        }), encoding="utf-8")
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    summary = loaders(app, "gen", now)["gen"]()["summary"]
    assert summary["total"] == 2
    assert summary["running"] == 1
    assert summary["historical"] == 1


def test_gen_settled_states_never_age_into_stale_but_running_does(tmp_path):
    app = _app(tmp_path)
    for code, state in (("fz", "frozen"), ("aw", "awaiting_ruling"), ("er", "error"), ("run", "running")):
        task = Path(app.strategies_dir) / code
        task.mkdir()
        (task / "流程狀態.json").write_text(json.dumps({
            "title": code, "state": state, "updated": "2026-11-23T00:00:00+00:00",
        }), encoding="utf-8")
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    panel = loaders(app, "gen", now)["gen"]()
    by_code = {card["code"]: card for card in panel["cards"]}
    assert by_code["fz"]["state"] != "stale"
    assert by_code["aw"]["state"] == "action_required"
    assert by_code["er"]["state"] == "fault"
    assert by_code["run"]["state"] == "stale"
    s = panel["summary"]
    assert (s["frozen"], s["needs_you"], s["failed"], s["running"], s["historical"]) == (1, 1, 1, 0, 1)


def test_gen_rows_follow_api_gen_derived_states(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fx.data import config
    from fx.genflow import flow
    monkeypatch.setattr(config, "ROOT", tmp_path)
    source = tmp_path / "config" / "superseded.yaml"
    source.parent.mkdir()
    source.write_text("old: {by: new, basis: x}", encoding="utf-8")
    reads = Mock(wraps=flow.superseded)
    monkeypatch.setattr(flow, "superseded", reads)
    app = _app(tmp_path)
    for code, state in (("old", "engine_gap"), ("bb", "freezable"), ("ok", "frozen")):
        task = Path(app.strategies_dir) / code
        task.mkdir()
        (task / "流程狀態.json").write_text(json.dumps({
            "title": code, "state": state, "updated": "2026-11-27T00:00:00+00:00",
        }), encoding="utf-8")
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    panel = loaders(app, "gen", now)["gen"]()
    assert reads.call_count == 1
    from fx.web.projection_pages import _task_rows
    states = {r["code"]: r["state"] for r in _task_rows(app)}
    assert states == {"old": "superseded", "bb": "review_failed", "ok": "frozen"}
    assert {c["code"] for c in panel["cards"]} == {"bb", "ok"}
    s = panel["summary"]
    assert (s["total"], s["failed"], s["frozen"], s["needs_you"]) == (2, 1, 1, 0)
    source.write_text("ok: {by: new, basis: x}", encoding="utf-8")
    assert {r["code"]: r["state"] for r in _task_rows(app)} == {
        "old": "engine_gap", "bb": "review_failed", "ok": "superseded"}
    assert reads.call_count == 3


def test_gen_card_shows_workspace_tool_failure(tmp_path):
    app = _app(tmp_path)
    task = Path(app.strategies_dir) / "alpha"
    task.mkdir()
    note = "生成工具未成功讀取工作材料，無法核實交易引擎限制。"
    (task / "流程狀態.json").write_text(json.dumps({
        "state": "error", "state_note": note, "updated": "2026-12-01T15:00:00+00:00",
        "steps": [{"step": "sheet", "failure_kind": "tool_blocked", "finished": "2026-12-01T15:00:00+00:00"}],
    }), encoding="utf-8")
    panel = loaders(app, "gen", datetime(2026, 12, 2, tzinfo=timezone.utc))["gen"]()
    card, = panel["cards"]
    assert (card["state"], card["state_label"], card["display_message"]) == ("fault", "生成工具受阻", note)
    assert panel["summary"]["failed"] == 1


def test_screen_jobs_current_excludes_stale_and_missing_timestamps():
    class ScreenJobs:
        def listing(self):
            return {"jobs": [
                {"id": "111111111111", "code": "fresh", "state": "running",
                 "started": "2026-11-27T00:00:00+00:00"},
                {"id": "222222222222", "code": "old", "state": "running",
                 "started": "2026-11-01T00:00:00+00:00"},
                {"id": "333333333333", "code": "missing", "state": "queued"},
            ]}

    from fx.web.projection_pages import _screen_jobs
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    panel = _screen_jobs(SimpleNamespace(screen_jobs=ScreenJobs()), now)
    assert [row["code"] for row in panel["current"]] == ["fresh"]
    assert {row["status"] for row in panel["stale_work"]} == {"stale", "unknown"}


def test_batches_exclude_stale_running_from_current_and_group_faults(tmp_path):
    class BatchManager:
        def listing(self):
            return {"batches": [
                {"id": "fresh", "state": "running", "updated_at": "2026-11-27T00:00:00+00:00"},
                {"id": "old", "state": "running", "updated_at": "2026-11-25T00:00:00+00:00"},
                {"id": "broken", "state": "halted", "updated_at": "2026-11-27T00:00:00+00:00"},
            ]}

    from fx.web.projection_pages import _batches
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    server = SimpleNamespace(batch_manager=BatchManager())
    panel = _batches(server, now)
    assert [row["id"] for row in panel["current"]] == ["fresh"]
    stale_card = next(card for card in panel["cards"] if card["batch_id"] == "old")
    assert stale_card["state"] == "stale"
    assert [(row["id"], row["status"], row["reason_code"]) for row in panel["stale_work"]] == [
        ("old", "stale", "BATCH_ACTIVE_STALE")]
    assert [(row["id"], row["status"], row["reason_code"]) for row in panel["fault_work"]] == [
        ("broken", "fault", "BATCH_HALTED")]
    app = _app(tmp_path)
    screen_panel = loaders(app, "screen", now, server=server)["batches"]()
    system_panel = loaders(app, "system", now, server=server)["batches"]()
    for page_panel in (screen_panel, system_panel):
        assert [row["id"] for row in page_panel["current"]] == ["fresh"]
        assert [row["id"] for row in page_panel["stale_work"]] == ["old"]
        assert [row["id"] for row in page_panel["fault_work"]] == ["broken"]


def test_batch_projection_uses_freshness_from_the_control_snapshot():
    from fx.web.projection_pages import _batches

    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    row = {"id": "active", "state": "running", "updated_at": now.isoformat(),
           "freshness": "stale", "stale": True, "age_seconds": 90000,
           "freshness_threshold_seconds": 86400, "control_reason": "批次資料已過期"}
    manager = SimpleNamespace(listing=lambda: {"batches": [row]})
    panel = _batches(SimpleNamespace(batch_manager=manager), now)
    assert not panel["current"]
    assert [item["id"] for item in panel["stale_work"]] == ["active"]
    assert panel["cards"][0]["freshness_age_seconds"] == 90000
    assert panel["cards"][0]["next_action"] == row["control_reason"]


def test_handler_dispatch_projection_is_read_only_and_post_rejected(tmp_path, monkeypatch):
    from fx.web.server import Handler
    from fx.shadow import feed

    app = _app(tmp_path)
    app.runs_dir = tmp_path / "runs"
    app.shadow_root = tmp_path / "shadow"
    app.operations_root = app.runs_dir / "_operations"
    app.runs_dir.mkdir()
    app.shadow_root.mkdir()
    app.operations_root.mkdir(parents=True)
    (app.operations_root / "admission.json").write_text(json.dumps({
        "schema": "fx-operation-admission-v1", "closed": True,
        "closed_at": "2026-11-26T23:59:00+00:00",
    }), encoding="utf-8")
    monkeypatch.setattr(feed, "load_routes", lambda: {})

    def snapshot(root):
        paths = [root, *root.rglob("*")]
        return {p.relative_to(root.parent): (p.stat().st_mtime_ns, p.stat().st_size, p.is_dir()) for p in paths}

    before = snapshot(tmp_path)
    calls = []
    lease_calls = []

    class AdmissionGate:
        def work_lease(self, source):
            lease_calls.append(source)
            raise AssertionError("projection requests must not acquire a work lease")

    server = SimpleNamespace(app=app, admission_gate=AdmissionGate(), _admission_closed=False)

    def handler(method, page):
        instance = object.__new__(Handler)
        instance.path = f"/api/projection/{page}"
        instance.server = server
        instance.close_connection = False
        instance._host_ok = lambda: True
        instance._json = lambda status, payload: calls.append((status, payload))
        instance._dispatch(method)
        return calls[-1]

    for page in ("overview", "gen", "screen", "shadow", "system"):
        status, payload = handler("GET", page)
        assert status == 200 and payload["page"] == page
    status, payload = handler("POST", "gen")
    assert status == 405
    assert lease_calls == []
    after = snapshot(tmp_path)
    assert after == before
