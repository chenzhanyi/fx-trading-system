"""Isolated acceptance checks for console batch migration and safe quiesce.

Every filesystem path and native operation in this module is a temporary
fixture. The tests do not start launchd services or touch production ledgers.
"""
from __future__ import annotations

import http.client
import json
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from fx.data import config
from fx.operations.admission import AdmissionGate
from fx.operations.batches import BatchOperations, ConsoleBatchScheduler
from fx.web.server import make_server


TOKEN = "migration-acceptance-token"
SEGMENTS = {"tune": ["2015-01-01", "2023-12-20"],
            "validate": ["2023-12-20", "2024-01-01"],
            "holdout": ["2024-01-01", None]}


def _manifest():
    import hashlib

    body = {"batches": [{"number": 1, "sha256": "batch-1",
                          "keys": ["candidate:I01"], "family_ids": {},
                          "idea_snapshots": {}}]}
    body["manifest_sha256"] = hashlib.sha256(json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False).encode()).hexdigest()
    return body


def _batch_ops(root, *, native_plan=None, native_action=None,
               quota=None, guards=None):
    state = root / "runs" / "_operations"
    reports = root / "reports"
    ops = BatchOperations(repo_root=root, state_root=state, reports_root=reports,
        native_plan=native_plan or (lambda: None),
        native_action=native_action or (lambda *_: None),
        quota_reader=quota or (lambda: {"remaining_percent": 80}),
        guard_reader=guards or (lambda: {"development_busy": False, "model_ok": True}))
    manifest = _manifest()
    ops._manifest_rows = lambda: [("main", root / "docs/main.json", manifest,
        state / "main-batch-coordinator", reports / "main-batches")]
    return ops


def _control_body(row):
    return {"manifest_sha256": row["manifest_sha256"],
            "version": row["version"], "request_id": uuid4().hex,
            "batch_number": row["batch_number"],
            "session_generation": row["session_generation"],
            "row_id": row["row_id"], "round": row["round"],
            "plan_id": row["native_plan"]["id"]}


class _Coordinator:
    def managed_tick(self, *_args, **_kwargs):
        return {"state": "idle"}


class _Tracker:
    def run_tracker(self, **_kwargs):
        return 0


class _Gen:
    provider = "fixture"

    def list(self):
        return {"tasks": [], "queue": {"paused": False}}


def _server(root, ops, scheduler):
    runs, data, strategies = root / "runs", root / "data", root / "strategies"
    runs.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    strategies.mkdir(parents=True, exist_ok=True)
    settings = {"bridge": {"live_dir": str(root / "live"),
                            "state_file": str(root / "bridge-state.json")},
                "quality": {"gap_minutes": 30}}
    server = make_server(0, runs_dir=runs, data_dir=data, segments=SEGMENTS,
        symbols=config.symbols(), registry={}, strategies_dir=strategies, gen=_Gen(),
        token=TOKEN, console_opts={"roadmap_path": root / "roadmap.yaml",
            "holdout_log": root / "holdout.log", "validation_log": root / "validation.log",
            "template_path": root / "template.md", "cache_dir": root / "cache",
            "settings": settings, "git_root": root}, batch_manager=ops,
        operations_quiesce=scheduler.quiesce, operations_release=scheduler.release_quiesce)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _post(server, path, body):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
    conn.request("POST", path, json.dumps(body),
                 {"Content-Type": "application/json", "X-FX-Token": TOKEN})
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    return response.status, json.loads(raw)


def _close_server(server, thread):
    server.shutdown()
    thread.join(timeout=3)
    server.optimizer.close()
    server.screen_jobs.shutdown()
    server.jobs.shutdown()
    server.server_close()


def test_quota_pause_can_resume_without_losing_pause_marker(tmp_path):
    quota = {"value": None}
    ops = _batch_ops(tmp_path, quota=lambda: quota["value"])
    row = ops.listing()["batches"][0]
    paused = ops.control(row["id"], "pause", _control_body(row))["batch"]
    pause_file = tmp_path / "runs/_operations/main-batch-coordinator/cohorts/batch-001/first-round/PAUSE"
    assert pause_file.is_file()

    with pytest.raises(RuntimeError, match="quota is unknown"):
        ops.control(row["id"], "resume", _control_body(paused))
    assert pause_file.is_file()

    quota["value"] = {"remaining_percent": 45}
    resumed = ops.control(row["id"], "resume", _control_body(ops.detail(row["id"])))
    assert resumed["ok"] and not pause_file.exists()


def test_r2_cancel_is_round_scoped_and_never_pauses_native_plan(tmp_path):
    actions = []
    plan = {"id": "native-ad-hoc", "state": "running"}
    ops = _batch_ops(tmp_path, native_plan=lambda: plan,
                     native_action=lambda *args: actions.append(args))
    manifest = _manifest()
    cp_dir = tmp_path / "runs/_operations/main-batch-coordinator"
    cp_dir.mkdir(parents=True)
    (cp_dir / "checkpoint.json").write_text(json.dumps({
        "updated_at": time.time(),
        "active_batch": {"number": 1, "plan_id": "native-ad-hoc", "phase": "second_round"}}))
    reports = tmp_path / "reports/main-batches"
    reports.mkdir(parents=True)
    (reports / "batch-01.json").write_text(json.dumps({
        "manifest_sha256": manifest["manifest_sha256"],
        "screen": {"candidate:I01": {"category": "first_round_pass", "first_round_passed": True}},
        "second_round_tracking": {"candidate:I01": {"state": "waiting"}}}))

    row = ops.listing()["batches"][0]
    assert row["round"] == "second"
    result = ops.control(row["id"], "cancel", _control_body(row))
    r2 = cp_dir / "cohorts/batch-001/second-round"
    assert result["ok"] and (r2 / "CANCEL").is_file()
    assert not (cp_dir / "cohorts/batch-001/first-round/CANCEL").exists()
    assert actions == []  # second-round tracking is not a native plan cancellation


def test_quiesce_timeout_can_be_rolled_back_after_existing_lease_drains(tmp_path):
    ops = _batch_ops(tmp_path)
    gate = AdmissionGate(tmp_path / "runs/_operations")
    scheduler = ConsoleBatchScheduler(ops, gate, repo_root=tmp_path,
        coordinator=_Coordinator(), tracker=_Tracker(), active_work=lambda: [])
    server, thread = _server(tmp_path, ops, scheduler)
    entered = threading.Event()
    leave = threading.Event()

    def existing_operation():
        with server.admission_gate.work_lease("fixture-existing-plan"):
            entered.set()
            leave.wait(timeout=3)

    worker = threading.Thread(target=existing_operation)
    worker.start()
    assert entered.wait(timeout=2)
    try:
        status, result = _post(server, "/api/operations/quiesce", {"timeout_seconds": 0.05})
        assert status == 409 and result["state"] == "draining"
        assert server.admission_gate.status()["closed"]
        assert worker.is_alive()  # quiesce never kills admitted work
        token = result["token"]
        leave.set()
        worker.join(timeout=2)
        assert not worker.is_alive()

        status, released = _post(server, "/api/operations/quiesce/release", {"token": token})
        assert status == 202 and released["state"] == "released"
        assert not server.admission_gate.status()["closed"]
        assert not server._admission_closed
    finally:
        leave.set()
        worker.join(timeout=2)
        _close_server(server, thread)


def test_quiesce_only_resumes_a_plan_it_paused_itself(tmp_path):
    actions = []
    plan = {"id": "ad-hoc-plan", "state": "paused", "counts": {"running": 0}}
    ops = _batch_ops(tmp_path, native_plan=lambda: dict(plan),
                     native_action=lambda *args: actions.append(args))
    gate = AdmissionGate(tmp_path / "admission")
    scheduler = ConsoleBatchScheduler(ops, gate, repo_root=tmp_path,
        coordinator=_Coordinator(), tracker=_Tracker(), active_work=lambda: [])

    receipt = scheduler.quiesce({"token": "a" * 24, "timeout_seconds": 0.1})
    assert receipt["drained"] and receipt["paused_by_quiesce"] is False
    released = scheduler.release_quiesce({"token": "a" * 24})
    assert released["released"] and not released["resumed_owned_plan"]
    assert actions == []


def test_quiesce_waits_for_native_item_and_resumes_only_its_owned_pause(tmp_path):
    actions = []
    plan = {"id": "plan-ad-hoc", "state": "running", "counts": {"running": 1}}

    def native_action(action, plan_id):
        actions.append((action, plan_id))
        if action == "pause":
            plan["state"] = "paused"
        elif action == "resume":
            plan["state"] = "running"

    ops = _batch_ops(tmp_path, native_plan=lambda: dict(plan),
        native_action=native_action, quota=lambda: {"remaining_percent": 50},
        guards=lambda: {"development_busy": False, "model_ok": True})
    gate = AdmissionGate(tmp_path / "admission")
    active = ["native-item-1"]
    scheduler = ConsoleBatchScheduler(ops, gate, repo_root=tmp_path,
        coordinator=_Coordinator(), tracker=_Tracker(), active_work=lambda: list(active))
    result = {}

    def drain():
        result.update(scheduler.quiesce({"token": "b" * 24, "timeout_seconds": 2}))

    thread = threading.Thread(target=drain)
    thread.start()
    deadline = time.monotonic() + 1
    while not actions and time.monotonic() < deadline:
        time.sleep(0.01)
    assert actions == [("pause", "plan-ad-hoc")]
    assert plan["state"] == "paused" and active == ["native-item-1"]
    time.sleep(0.05)
    assert thread.is_alive()  # running work is allowed to finish; it is not killed
    plan["counts"]["running"] = 0
    active.clear()
    thread.join(timeout=2)
    assert not thread.is_alive() and result["drained"]
    released = scheduler.release_quiesce({"token": "b" * 24})
    assert released["resumed_owned_plan"]
    assert actions == [("pause", "plan-ad-hoc"), ("resume", "plan-ad-hoc")]


def test_r2_cancel_marker_blocks_retry_and_does_not_reinvoke_native_entry(tmp_path, monkeypatch):
    import importlib.util
    import sqlite3

    script = Path(__file__).parents[1] / "scripts/track_main_batch_second_round.py"
    spec = importlib.util.spec_from_file_location("migration_acceptance_tracker", script)
    tracker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tracker)

    state = tmp_path / "state"
    r2 = state / "cohorts/batch-004/second-round"
    r2.mkdir(parents=True)
    (r2 / "CANCEL").write_text("cancelled\n")
    monkeypatch.setattr(tracker, "STATE_DIR", state)
    monkeypatch.setattr(tracker, "PAUSE_FILE", state / "PAUSE")
    assert tracker._work_block(batch_number=4) == "cancelled_by_operator"

    db_path = tmp_path / "lineage.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript("""
        CREATE TABLE families(symbol TEXT, family_id TEXT, classification TEXT, source_evidence TEXT,
          source_hash TEXT, max_version_seq INTEGER, upgrades INTEGER, n INTEGER, created_at TEXT);
        CREATE TABLE versions(symbol TEXT, family_id TEXT, version_id TEXT, sequence INTEGER, strategy_code TEXT,
          freeze_fingerprints TEXT, upgrade_reason TEXT, tested_variant TEXT, source_evidence TEXT, created_at TEXT);
        CREATE TABLE first_round_reservations(symbol TEXT, family_id TEXT, version_id TEXT, request_id TEXT,
          request_fingerprint TEXT, ruleset_id TEXT, rules_hash TEXT, created_at TEXT);
        CREATE TABLE holdout_reservations(reservation_id TEXT, symbol TEXT, family_id TEXT, version_id TEXT,
          request_id TEXT, start_utc TEXT, end_exclusive_utc TEXT, ruleset_id TEXT, rules_hash TEXT,
          status TEXT, detail TEXT, created_at TEXT, updated_at TEXT);
        INSERT INTO families VALUES('EURUSD','family-4','B','{}','hash',1,0,1,'now');
        INSERT INTO versions VALUES('EURUSD','family-4','CODE4:v1',1,'CODE4','{}',NULL,NULL,'{}','now');
        INSERT INTO first_round_reservations VALUES('EURUSD','family-4','CODE4:v1','first','fp','rules','hash','now');
        """)
    report = tmp_path / "batch-04.json"
    report.write_text(json.dumps({
        "batch": 4,
        "items": [{"key": "candidate:I01", "code": "CODE4",
                   "freeze_evidence": {"version": 1}}],
        "source_locks": {"candidate:I01": {"family_id": "family-4", "index_symbol": "EURUSD"}},
        "screen": {"candidate:I01": {"code": "CODE4", "version": 1, "symbol": "EURUSD",
            "family_id": "family-4", "category": "first_round_pass", "first_round_passed": True}},
    }), encoding="utf-8")
    calls = []
    result = tracker.track_report(report, ledger_path=db_path, audit_path=tmp_path / "audit.jsonl",
        settings={}, blocked_reason="cancelled_by_operator",
        qualification_fn=lambda *_: calls.append("qualification"),
        run_cli=lambda *_: calls.append("native"), checked_at="2026-11-20T00:00:00Z")
    row = result["candidate:I01"]
    assert row["state"] == "cancelled_by_operator" and row["retry_allowed"] is False
    assert calls == []


@pytest.mark.parametrize("service", ["console", "bridge", "shadow", "relay-demo",
                                      "relay-office", "cot-poll", "cot-sync"])
def test_legacy_service_pid_is_reported_but_never_booted_out(tmp_path, monkeypatch, service):
    from scripts import system_manager as manager

    # The old PID is discoverable as an unmanaged process. The migration must
    # leave it running and must not issue launchctl disable/bootout.
    commands = {
        "console": ("python", "python -u -m fx serve"),
        "bridge": ("python", "python -u -m fx bridge"),
        "shadow": ("python", "python -u -m fx shadow run"),
        "relay-demo": ("python", "python scripts/bridge_ssh_relay.py windows-mt4"),
        "relay-office": ("ssh", "ssh fxoffice@100.86.44.110 -R 127.0.0.1:80:127.0.0.1:8790"),
        "cot-poll": ("python", "python -m fx.operations.cot_service poll-daemon --interval-seconds 900"),
        "cot-sync": ("python", "python -m fx.operations.cot_service sync-daemon --host windows-mt4 --interval-seconds 900"),
    }
    monkeypatch.setattr(manager, "_process_table", lambda *_args: [
        f"4711 1 {tmp_path}/.venv/bin/{commands[service][0]} {commands[service][1]}"])
    # Modern ownership detection verifies the process working directory as
    # well as argv, matching the real `lsof` check without depending on a host PID.
    monkeypatch.setattr(manager, "_process_cwd", lambda _pid: str(tmp_path))
    monkeypatch.setattr(manager, "_pid", lambda *_args: None)
    monkeypatch.setattr(manager, "_loaded", lambda *_args: False)
    calls = []
    monkeypatch.setattr(manager, "_launchctl", lambda *args, **_kwargs:
                        calls.append(args) or (_ for _ in ()).throw(AssertionError("must not signal legacy PID")))
    ok, detail = manager._stop_one(service, {service: (service, [], None)}, tmp_path)
    assert not ok and "未受管理" in detail
    assert manager._unmanaged_process(service, tmp_path).endswith("PID 4711；未接管或停止")
    assert calls == []


def test_ordered_cot_pull_refreshes_persisted_release_schedule_and_poll_status(tmp_path, monkeypatch):
    from fx.data import config
    from fx.operations import cot_pull, cot_service
    from fx.operations import cot_status
    from fx.operations.cot_status import status_path

    cot_root = tmp_path / "cot"
    monkeypatch.setattr(config, "cot_data_dir", lambda: cot_root)
    polled = []
    expected_release = {"report_date": "2026-11-10", "release_precision": "official_cftc_receipt_time"}
    expected_schedule = {"state": "current", "source_sha256": "a" * 64}
    monkeypatch.setattr(cot_service, "_run_poll_once", lambda _root: (
        polled.append("poll") or {"appended": 8, "rejected_or_unavailable": []}))
    # Exercise the real refresh function's return contract: it returns the
    # complete status snapshot, not the release object itself.
    monkeypatch.setattr(cot_status, "_read_verified_latest_release",
                        lambda *_args, **_kwargs: expected_release)
    monkeypatch.setattr(cot_service, "capture_schedule", lambda *_args, **_kwargs: expected_schedule)

    result = cot_pull._poll_step(tmp_path)
    second = cot_pull._poll_step(tmp_path)
    saved = json.loads(status_path(tmp_path).read_text(encoding="utf-8"))
    assert result["state"] == second["state"] == "success" and polled == ["poll", "poll"]
    assert saved["poll"]["state"] == "success"
    assert saved["latest_verified_release"] == expected_release
    assert "latest_verified_release" not in saved["latest_verified_release"]
    assert saved["schedule"] == expected_schedule


def test_single_poll_entry_does_not_verify_the_large_base_twice(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from fx.data import config
    from fx.operations.cot_service import DEFAULT_BASE_SHA, _run_poll_once

    monkeypatch.setattr(config, "cot_data_dir", lambda: tmp_path / "cot")
    calls = []
    poller = SimpleNamespace(feed_id_for_manifest_sha=lambda sha: "feed-" + sha[:8],
        poll_once=lambda data_root, base_sha, live_root: (
            calls.append((data_root, base_sha, live_root)) or {"appended": 0}))
    monkeypatch.setitem(sys.modules, "cot_poll_live", poller)
    # The implementation must delegate its single source verification to
    # poll_once rather than constructing CotStore with verify_sources twice.
    assert _run_poll_once(tmp_path) == {"appended": 0}
    assert calls == [(tmp_path / "cot", DEFAULT_BASE_SHA,
                      tmp_path / "cot/live" / f"feed-{DEFAULT_BASE_SHA[:8]}")]


def test_poll_sync_daemons_retry_only_busy_shared_lease_with_bounded_delay(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    from fx.operations import cot_service

    outcomes = iter([
        {"state": "busy", "retryable_lease_contention": True},
        {"state": "busy", "retryable_lease_contention": True},
        {"state": "success", "retryable_lease_contention": False},
    ])
    calls = []
    monkeypatch.setattr(cot_service, "_singleton", lambda *_args: nullcontext())
    monkeypatch.setattr(cot_service, "_service_cycle", lambda *_args: calls.append("cycle") or next(outcomes))

    class StopAfterNormalInterval:
        def __init__(self): self.delays = []
        def wait(self, delay):
            self.delays.append(delay)
            return delay == 900

    stop = StopAfterNormalInterval()
    result = cot_service.daemon("cot-poll", root=tmp_path, stop_event=stop)
    capsys.readouterr()
    assert result["state"] == "success" and len(calls) == 3
    assert stop.delays == [15, 30, 900]


@pytest.mark.parametrize("outcome", [
    {"state": "success"},
    {"state": "quiesced", "retryable_lease_contention": False},
])
def test_daemon_does_not_retry_completed_work_or_quiesce(outcome, tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    from fx.operations import cot_service

    calls = []
    monkeypatch.setattr(cot_service, "_singleton", lambda *_args: nullcontext())
    monkeypatch.setattr(cot_service, "_service_cycle", lambda *_args: calls.append(1) or outcome)

    class StopAfterOneInterval:
        def __init__(self): self.delays = []
        def wait(self, delay):
            self.delays.append(delay)
            return delay == 900

    stop = StopAfterOneInterval()
    assert cot_service.daemon("cot-sync", root=tmp_path, stop_event=stop)["state"] == outcome["state"]
    capsys.readouterr()
    assert calls == [1] and stop.delays == [900]


def test_service_cycle_marks_only_shared_lease_contention_retryable(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from fx.operations import cot_service

    @contextmanager
    def contended(_root, *, blocking=False):
        assert blocking is False
        yield False

    monkeypatch.setattr(cot_service, "work_lease", contended)
    monkeypatch.setattr(cot_service, "_run_poll_once", lambda *_args: (_ for _ in ()).throw(
        AssertionError("poll must not start without lease")))
    busy = cot_service._service_cycle(tmp_path, "cot-poll")
    assert busy["state"] == "busy" and busy["retryable_lease_contention"] is True

    from fx.operations.admission import AdmissionClosed, AdmissionGate

    @contextmanager
    def quiesced(_self, _owner):
        raise AdmissionClosed("admission is quiesced")
        yield  # pragma: no cover

    monkeypatch.setattr(AdmissionGate, "work_lease", quiesced)
    monkeypatch.setattr(cot_service, "_run_sync_once", lambda *_args: (_ for _ in ()).throw(
        AssertionError("sync must not start while quiesced")))
    blocked = cot_service._service_cycle(tmp_path, "cot-sync", "windows-mt4")
    assert blocked["state"] == "waiting_for_admission"
    assert blocked.get("retryable_admission_closed") is True
    assert blocked.get("retryable_lease_contention") is not True


def test_one_click_home_sync_updates_manager_sync_receipt(tmp_path, monkeypatch):
    from fx.operations import cot_pull, cot_service
    from fx.operations.cot_status import read_status, update_status

    update_status({"sync": {"state": "success", "last_success_utc": "old"}}, tmp_path)
    receipt = {"state": "completed", "bytes": 4096}
    monkeypatch.setattr(cot_service, "_run_sync_once", lambda *_args: receipt)
    result = cot_pull._sync_step(tmp_path)
    status = read_status(tmp_path)["sync"]
    assert result["state"] == "success" and result["result"] == receipt
    assert status["state"] == "success" and status["result"] == receipt
    assert status["last_success_utc"] != "old" and status["error_summary"] is None


def test_failed_one_click_home_sync_preserves_last_success_and_publishes_error(tmp_path, monkeypatch):
    from fx.operations import cot_pull, cot_service
    from fx.operations.cot_status import read_status, update_status

    update_status({"sync": {"state": "success", "last_success_utc": "verified-previous"}}, tmp_path)
    monkeypatch.setattr(cot_service, "_run_sync_once", lambda *_args: (_ for _ in ()).throw(
        RuntimeError("worker unavailable")))
    result = cot_pull._sync_step(tmp_path)
    status = read_status(tmp_path)["sync"]
    assert result["state"] == "error" and "worker unavailable" in result["error_summary"]
    assert status["state"] == "error" and status["last_success_utc"] == "verified-previous"


def test_pull_summary_fails_closed_on_ambiguous_step_and_keeps_later_steps_visible(tmp_path):
    from fx.operations.cot_pull import PullCoordinator, STEPS, _default

    called = []
    runners = {name: (lambda name=name: called.append(name) or
        ({"state": "ambiguous", "error_summary": "來源 ID 對應不明"} if name == "fxcm_demo02"
         else {"state": "success"})) for name in STEPS}
    coordinator = PullCoordinator(tmp_path, runners)
    status = _default()
    steps = [{"id": name, "state": "queued", "result": None, "error_summary": None} for name in STEPS]
    failures = []
    coordinator._run_steps(status, steps, failures)

    assert called == list(STEPS)
    assert steps[0]["state"] == "ambiguous" and steps[0]["error_summary"] == "來源 ID 對應不明"
    assert steps[1:][0]["state"] == "success"
    assert failures == ["fxcm_demo02: ambiguous"]


def test_pull_runner_without_structured_success_is_not_counted_as_success(tmp_path):
    from fx.operations.cot_pull import PullCoordinator, _default

    coordinator = PullCoordinator(tmp_path, {"fxcm_demo02": lambda: "done"})
    status = _default()
    steps = [{"id": "fxcm_demo02", "state": "queued"}]
    failures = []
    coordinator._run_steps(status, steps, failures)

    assert steps[0]["state"] == "unknown"
    assert steps[0]["error_summary"]
    assert failures == ["fxcm_demo02: unknown"]


def test_office_secondary_sync_failure_is_partial_and_keeps_home_success(tmp_path, monkeypatch):
    """2026-11-22：家裡成功、辦公室失敗 ⟹ 整體「部分完成」，家裡的成功時間照記；未登記種子的工作站不同步。"""
    from fx.operations import cot_service
    from fx.operations.cot_status import read_status
    calls = []

    def run(_root, host_id):
        calls.append(host_id)
        if host_id == "windows-office":
            raise RuntimeError("office unreachable")
        return {"noop": True}
    monkeypatch.setattr(cot_service, "_run_sync_once", run)
    monkeypatch.setattr(cot_service, "_secondary_ready", lambda host_id: True)
    result = cot_service.sync_once_and_refresh(tmp_path, "windows-mt4")
    status = read_status(tmp_path)["sync"]
    assert calls == ["windows-mt4", "windows-office"]
    assert result["state"] == "partial" and "辦公室" in result["error_summary"]
    assert status["last_success_utc"] and status["secondary"]["windows-office"]["state"] == "error"

    calls.clear()
    monkeypatch.setattr(cot_service, "_secondary_ready", lambda host_id: False)
    assert cot_service.sync_once_and_refresh(tmp_path, "windows-mt4")["state"] == "success"
    assert calls == ["windows-mt4"]


def test_home_sync_failure_skips_office(tmp_path, monkeypatch):
    from fx.operations import cot_service
    calls = []
    monkeypatch.setattr(cot_service, "_run_sync_once", lambda _r, h: calls.append(h) or (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(cot_service, "_secondary_ready", lambda host_id: True)
    assert cot_service.sync_once_and_refresh(tmp_path, "windows-mt4")["state"] == "error"
    assert calls == ["windows-mt4"]


def test_sync_guard_allows_only_approved_workers():
    import sys
    from pathlib import Path
    from types import SimpleNamespace
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import cot_sync_live_head as s
    bad = SimpleNamespace(id="windows-other", enabled=True, research_enabled=True, market_cache_only=True)
    home_no_cache = SimpleNamespace(id="windows-mt4", enabled=True, research_enabled=True, market_cache_only=False)
    office_no_research = SimpleNamespace(id="windows-office", enabled=True, research_enabled=False, market_cache_only=False)
    for host in (bad, home_no_cache, office_no_research):
        with __import__("pytest").raises(ValueError, match="restricted"):
            s.sync_once(host=host, cot_root=Path("/nonexistent"), base_sha="x", receipt_log=Path("/nonexistent/r.jsonl"))
