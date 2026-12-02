from __future__ import annotations

from pathlib import Path

import pytest

from fx.operations.batches import BatchOperations
from fx.operations.admission import AdmissionGate
from fx.operations.batches import ConsoleBatchScheduler


def _manifest():
    import hashlib
    data = {"batches": [{"number": 1, "sha256": "batchsha", "keys": [f"k{i}:I01" for i in range(30)],
                        "family_ids": {}, "idea_snapshots": {}}]}
    data["manifest_sha256"] = hashlib.sha256(__import__("json").dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return data


def _ops(tmp_path, *, quota=None, guards=None, native=None):
    import json
    import time
    obj = BatchOperations(repo_root=tmp_path, state_root=tmp_path / "state",
                          reports_root=tmp_path / "reports",
                          native_plan=lambda: native,
                          native_action=lambda _action, _plan_id: None,
                          quota_reader=lambda: quota,
                          guard_reader=lambda: guards or {"development_busy": False, "model_ok": True})
    manifest = _manifest()
    state_dir = tmp_path / "state" / "main-batch-coordinator"
    state_dir.mkdir(parents=True, exist_ok=True)
    if not (state_dir / "checkpoint.json").exists():
        (state_dir / "checkpoint.json").write_text(json.dumps({"updated_at": time.time()}), encoding="utf-8")
    obj._manifest_rows = lambda: [("main", tmp_path / "docs" / "main.json", manifest,
                                   tmp_path / "state" / "main-batch-coordinator",
                                   tmp_path / "reports" / "main")]
    return obj


def _body(row):
    import uuid
    return {"manifest_sha256": row["manifest_sha256"], "batch_number": row["batch_number"],
            "session_generation": row["session_generation"], "row_id": row["row_id"],
            "plan_id": row["native_plan"]["id"], "version": row["version"],
            "request_id": str(uuid.uuid4())}


def _archive_native_cancel(tmp_path, plan):
    import json
    path = tmp_path / "state/inbox/轉換計劃.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"history": [dict(plan)]}, ensure_ascii=False), encoding="utf-8")


def test_batch_controls_are_durable_stale_checked_and_terminal_cancel(tmp_path):
    ops = _ops(tmp_path, quota={"remaining_percent": 80})
    row = ops.listing()["batches"][0]
    body = _body(row)
    assert row["id"] == "main:001" and row["total"] == 30
    paused = ops.control(row["id"], "pause", body)["batch"]
    cohort = tmp_path / "state/main-batch-coordinator/cohorts/batch-001/first-round"
    assert paused["control"]["pause_requested"] and (cohort / "PAUSE").exists()
    stale_resume = dict(body, request_id="stale-resume")
    with pytest.raises(ValueError, match="stale"):
        ops.control(row["id"], "resume", stale_resume)
    resumed = ops.control(row["id"], "resume", _body(paused))["batch"]
    assert not resumed["control"]["pause_requested"]
    cancelled = ops.control(row["id"], "cancel", _body(resumed))["batch"]
    assert cancelled["control"]["cancel_requested"]
    assert (cohort / "CANCEL").exists()
    with pytest.raises(ValueError, match="terminal/cancelled"):
        ops.control(row["id"], "resume", _body(cancelled))


@pytest.mark.parametrize("state", ["expired", "terminal", "version"])
@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_rejected_batch_controls_do_not_create_control_files(tmp_path, state, action):
    import json
    import time
    ops = _ops(tmp_path)
    row = ops.listing()["batches"][0]
    body = _body(row)
    if state == "expired":
        ops.clock = lambda: time.time() + 2 * 86400
        body["version"] = ops.detail(row["id"])["version"]
    elif state == "terminal":
        cp = tmp_path / "state/main-batch-coordinator/checkpoint.json"
        cp.write_text(json.dumps({"updated_at": time.time(), "completed": {"1": {"plan_id": "done"}}}), encoding="utf-8")
        row = ops.detail(row["id"])
        body = _body(row)
    else:
        body["version"] = "0" * 64
    with pytest.raises(ValueError):
        ops.control(row["id"], action, body)
    assert not list((tmp_path / "state").glob("**/control.lock"))
    assert not list((tmp_path / "state").glob("**/control.json"))
    assert not list((tmp_path / "state").glob("**/PAUSE"))
    assert not list((tmp_path / "state").glob("**/CANCEL"))


def test_control_availability_and_partial_native_pause_retry(tmp_path):
    import datetime
    plan = {"id": "native-retry", "state": "running", "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "counts": {"running": 1, "pending": 1}, "total": 2}
    calls = []
    fail = [True]

    def native_action(action, plan_id):
        calls.append((action, plan_id))
        if fail[0]:
            fail[0] = False
            raise OSError("injected native failure")
        plan["state"] = "paused"

    ops = _ops(tmp_path, native=plan)
    ops.native_plan = lambda: None if plan["state"] == "cancelled" else plan
    ops.native_action = native_action
    row = next(r for r in ops.listing()["batches"] if r["kind"] == "native")
    assert row["available_actions"] == ["pause", "cancel"]
    body = {"version": row["version"], "request_id": "retry-pause-1", "plan_id": row["native_plan"]["id"],
            "row_id": row["row_id"], "session_generation": row["session_generation"], "round": "native"}
    first = ops.control(row["id"], "pause", body)
    assert first["ok"] is False
    assert first["receipt"]["failed_step"] == "native_pause"
    assert first["receipt"]["completed_steps"] == ["control_marker"]
    assert first["receipt"]["pending_steps"] == ["native_pause", "save_generation"]
    assert first["receipt"]["retry_eligible"] is True
    marker = ops._native_control_dir("native-retry") / "PAUSE"
    marker_bytes = marker.read_bytes()
    fixed_mtime = marker.stat().st_mtime_ns - 10_000_000
    __import__("os").utime(marker, ns=(fixed_mtime, fixed_mtime))
    fixed_mtime = marker.stat().st_mtime_ns
    pending_row = ops.detail(row["id"])
    assert pending_row["available_actions"] == []
    assert pending_row["control_receipt"]["retry_eligible"] is True
    with pytest.raises(ValueError, match="未完成"):
        ops.control(row["id"], "cancel", {**body, "request_id": "new-request"})
    second = ops.control(row["id"], "pause", body)
    assert second["ok"] is True
    assert second["receipt"]["completed_steps"] == ["control_marker", "native_pause", "save_generation"]
    assert calls == [("pause", "native-retry"), ("pause", "native-retry")]
    assert marker.read_bytes() == marker_bytes
    assert marker.stat().st_mtime_ns == fixed_mtime
    control_path = ops._native_control_dir("native-retry") / "control.json"
    saved = __import__("json").loads(control_path.read_text())
    assert saved["session_generation"] == 1
    replay = ops.control(row["id"], "pause", body)
    assert replay["receipt"] == second["receipt"]
    assert calls == [("pause", "native-retry"), ("pause", "native-retry")]
    with pytest.raises(ValueError, match="request_id"):
        ops.control(row["id"], "cancel", body)


def test_malformed_checkpoint_is_readable_without_controls(tmp_path):
    ops = _ops(tmp_path)
    checkpoint = ops.state_root / "main-batch-coordinator" / "checkpoint.json"
    checkpoint.write_text("[]", encoding="utf-8")
    row = ops.detail("main:001")
    assert row["freshness"] == "fault"
    assert row["available_actions"] == []


@pytest.mark.parametrize("payload", ["[]", "null", "1", '"wrong"'])
def test_non_object_round_control_is_fault_and_disables_actions(tmp_path, payload):
    ops = _ops(tmp_path)
    round_dir = tmp_path / "state/main-batch-coordinator/cohorts/batch-001/first-round"
    round_dir.mkdir(parents=True)
    (round_dir / "control.json").write_text(payload, encoding="utf-8")
    row = ops.detail("main:001")
    assert row["freshness"] == "fault"
    assert row["available_actions"] == []


@pytest.mark.parametrize("payload", ["[]", "null", "1", '"wrong"', "false"])
@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_non_object_coordinator_control_is_fault_and_rejects_without_writes(tmp_path, payload, action):
    ops = _ops(tmp_path)
    coordinator = tmp_path / "state/main-batch-coordinator"
    control = coordinator / "control.json"
    control.write_text(payload, encoding="utf-8")
    row = ops.detail("main:001")
    assert row["freshness"] == "fault"
    assert row["available_actions"] == []
    before = {path: path.read_bytes() for path in coordinator.rglob("*") if path.is_file()}

    with pytest.raises(ValueError):
        ops.control(row["id"], action, {"version": row["version"], "request_id": f"bad-{action}"})

    after = {path: path.read_bytes() for path in coordinator.rglob("*") if path.is_file()}
    assert after == before


def test_completed_control_receipt_replay_rejects_corrupt_coordinator_without_writes(tmp_path):
    ops = _ops(tmp_path)
    row = ops.detail("main:001")
    body = _body(row)
    ops.control(row["id"], "pause", body)

    coordinator = tmp_path / "state/main-batch-coordinator"
    (coordinator / "control.json").write_text("[]", encoding="utf-8")
    before = {path: path.read_bytes() for path in coordinator.rglob("*") if path.is_file()}
    writes = []
    original_write = ops._atomic_control_write

    def capture_write(path, data):
        writes.append((path, dict(data)))
        return original_write(path, data)

    ops._atomic_control_write = capture_write
    with pytest.raises(ValueError, match="控制資料故障"):
        ops.control(row["id"], "pause", body)

    after = {path: path.read_bytes() for path in coordinator.rglob("*") if path.is_file()}
    assert after == before
    assert writes == []


def test_native_cancel_partial_receipt_remains_retryable_after_plan_leaves_listing(tmp_path):
    import datetime
    plan = {"id": "native-cancel-retry", "state": "paused",
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "counts": {"pending": 1}, "total": 1}
    calls = []
    ops = _ops(tmp_path, native=plan)
    ops.native_plan = lambda: None if plan["state"] == "cancelled" else plan
    ops.native_action = lambda action, plan_id: (calls.append((action, plan_id)), plan.update(state="cancelled"))
    row = next(r for r in ops.listing()["batches"] if r["kind"] == "native")
    body = {"version": row["version"], "request_id": "native-cancel-resume", "plan_id": row["native_plan"]["id"],
            "row_id": row["row_id"], "session_generation": row["session_generation"], "round": "native"}
    write = ops._atomic_control_write
    fail = [True]
    def injected(path, data):
        if fail[0] and data.get("session_generation") == 1:
            fail[0] = False
            raise OSError("generation save failure")
        write(path, data)
    ops._atomic_control_write = injected
    partial = ops.control(row["id"], "cancel", body)
    assert partial["receipt"]["pending_steps"] == ["save_generation"]
    assert all(item["id"] != row["id"] for item in ops.listing()["batches"])
    _archive_native_cancel(tmp_path, plan)
    before = (ops._native_control_dir(plan["id"]) / "control.json").read_bytes()
    with pytest.raises(ValueError, match="不可用|身份|identity"):
        ops.control(row["id"], "cancel", {**body, "plan_id": "other-plan"})
    assert (ops._native_control_dir(plan["id"]) / "control.json").read_bytes() == before
    complete = ops.control(row["id"], "cancel", body)
    assert complete["ok"] is True
    assert complete["receipt"]["completed_steps"] == ["control_marker", "native_cancel", "save_generation"]
    assert calls == [("cancel", "native-cancel-retry")]


def test_native_cancel_scheduler_completion_only_persists_generation(tmp_path):
    import datetime
    plan = {"id": "native-scheduler-cancel", "state": "paused",
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "counts": {"pending": 1}, "total": 1}
    calls = []
    fail = [True]
    def native_action(action, plan_id):
        calls.append((action, plan_id))
        if fail[0]:
            fail[0] = False
            raise OSError("native cancel failure")
        plan["state"] = "cancelled"
    ops = _ops(tmp_path, native=plan)
    ops.native_plan = lambda: None if plan["state"] == "cancelled" else plan
    ops.native_action = native_action
    row = next(r for r in ops.listing()["batches"] if r["kind"] == "native")
    body = {"version": row["version"], "request_id": "scheduler-cancel-recovery",
            "plan_id": plan["id"], "row_id": row["row_id"],
            "session_generation": row["session_generation"], "round": "native"}
    partial = ops.control(row["id"], "cancel", body)
    assert partial["receipt"]["pending_steps"] == ["native_cancel", "save_generation"]
    # Scheduler changes the native status; the plan is now absent from the control listing.
    plan["state"] = "paused"
    plan["counts"]["running"] = 0
    reconciled = ops.reconcile_native_cancel()
    assert reconciled == {"state": "cancelled", "plan_id": plan["id"]}
    calls_after_reconcile = list(calls)
    plan["state"] = "cancelled"
    assert all(item["id"] != row["id"] for item in ops.listing()["batches"])
    writes = []
    write = ops._atomic_control_write
    def capture(path, data):
        writes.append((path, data.get("session_generation")))
        write(path, data)
    ops._atomic_control_write = capture
    control_path = ops._native_control_dir(plan["id"]) / "control.json"
    before_unproven = control_path.read_bytes()
    with pytest.raises(ValueError, match="不可用|unknown"):
        ops.control(row["id"], "cancel", body)
    assert control_path.read_bytes() == before_unproven
    _archive_native_cancel(tmp_path, plan)
    complete = ops.control(row["id"], "cancel", body)
    assert complete["ok"] is True
    assert complete["receipt"]["completed_steps"] == ["control_marker", "native_cancel", "save_generation"]
    assert calls == calls_after_reconcile
    assert calls_after_reconcile == [("cancel", plan["id"]), ("cancel", plan["id"])]
    assert len(writes) >= 2
    assert all(path == ops._native_control_dir(plan["id"]) / "control.json" for path, _ in writes)
    assert writes[-1][1] == 1
    assert complete["receipt"]["externally_completed_steps"] == ["native_cancel"]


def test_stale_cancel_save_generation_receipt_still_listed_rejects_without_writes(tmp_path):
    import datetime
    plan = {"id": "native-stale-cancel", "state": "running",
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "counts": {"running": 1}, "total": 1}
    ops = _ops(tmp_path, native=plan)
    ops.native_plan = lambda: plan
    ops.native_action = lambda action, _plan_id: plan.update(state="paused") if action == "pause" else None
    row = next(r for r in ops.listing()["batches"] if r["kind"] == "native")
    body = {"version": row["version"], "request_id": "stale-native-cancel-save",
            "plan_id": plan["id"], "row_id": row["row_id"],
            "session_generation": row["session_generation"], "round": "native"}
    write = ops._atomic_control_write
    fail = [True]
    def injected(path, data):
        if fail[0] and data.get("session_generation") == 1:
            fail[0] = False
            raise OSError("generation save failure")
        write(path, data)
    ops._atomic_control_write = injected
    partial = ops.control(row["id"], "cancel", body)
    assert partial["receipt"]["pending_steps"] == ["save_generation"]
    assert next(r for r in ops.listing()["batches"] if r["id"] == row["id"])
    ops.clock = lambda: __import__("time").time() + 2 * 86400
    stale = ops.detail(row["id"])
    assert stale["stale"] is True
    assert stale["control_receipt"]["retry_eligible"] is False
    path = ops._native_control_dir(plan["id"]) / "control.json"
    before = path.read_bytes()
    writes = []
    ops._atomic_control_write = lambda *_args: writes.append(True)
    import json
    from threading import RLock
    from types import SimpleNamespace
    from test_web_admin_operations import _handler, _post
    server = SimpleNamespace(batch_manager=ops, token="test-token", console=object(), app=object(), jobs=None,
                             _admission_lock=RLock(), _admission_closed=True)
    request = _post(f"/api/batches/{row['id']}/cancel", json.dumps(body).encode())
    handler = _handler(server, request)
    handler.handle_one_request()
    assert handler.wfile.getvalue().startswith(b"HTTP/1.1 409 ")
    assert writes == []
    assert path.read_bytes() == before


def test_running_native_cancel_receipt_resumes_generation_after_scheduler_reconcile(tmp_path):
    import datetime
    plan = {"id": "native-running-cancel-retry", "state": "running",
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "counts": {"running": 1, "pending": 1}, "total": 2}
    calls = []
    ops = _ops(tmp_path, native=plan)
    ops.native_plan = lambda: None if plan["state"] == "cancelled" else plan

    def native_action(action, plan_id):
        calls.append((action, plan_id))
        if action == "pause":
            plan["state"] = "paused"
        elif action == "cancel":
            plan["state"] = "cancelled"

    ops.native_action = native_action
    row = next(r for r in ops.listing()["batches"] if r["kind"] == "native")
    body = {"version": row["version"], "request_id": "native-running-cancel-resume",
            "plan_id": row["native_plan"]["id"], "row_id": row["row_id"],
            "session_generation": row["session_generation"], "round": "native"}
    write = ops._atomic_control_write
    fail = [True]

    def injected(path, data):
        if fail[0] and data.get("session_generation") == 1:
            fail[0] = False
            raise OSError("generation save failure")
        write(path, data)

    ops._atomic_control_write = injected
    partial = ops.control(row["id"], "cancel", body)
    assert partial["ok"] is False
    assert partial["receipt"]["completed_steps"] == ["control_marker", "native_pause"]
    assert partial["receipt"]["failed_step"] == "save_generation"
    assert partial["receipt"]["pending_steps"] == ["save_generation"]

    plan["counts"]["running"] = 0
    reconciled = ops.reconcile_native_cancel()
    assert reconciled == {"state": "cancelled", "plan_id": plan["id"]}
    _archive_native_cancel(tmp_path, plan)
    assert all(item["id"] != row["id"] for item in ops.listing()["batches"])
    assert calls == [("pause", plan["id"]), ("cancel", plan["id"])]
    control_path = ops._native_control_dir(plan["id"]) / "control.json"
    receipt_before_retries = control_path.read_bytes()
    with pytest.raises(ValueError):
        ops.control(row["id"], "cancel", {**body, "version": "0" * 64})
    with pytest.raises(ValueError):
        ops.control(row["id"], "cancel", {**body, "request_id": "different-request"})
    assert control_path.read_bytes() == receipt_before_retries
    marker = ops._native_control_dir(plan["id"]) / "CANCEL"
    marker_bytes = marker.read_bytes()
    marker_mtime = marker.stat().st_mtime_ns

    complete = ops.control(row["id"], "cancel", body)
    assert complete["ok"] is True
    assert complete["receipt"]["completed_steps"] == ["control_marker", "native_pause", "save_generation"]
    assert complete["receipt"]["pending_steps"] == []
    assert calls == [("pause", plan["id"]), ("cancel", plan["id"])]
    assert marker.read_bytes() == marker_bytes
    assert marker.stat().st_mtime_ns == marker_mtime
    saved = __import__("json").loads(control_path.read_text())
    assert saved["session_generation"] == 1


def test_native_unknown_quota_resume_rejects_before_receipt_and_keeps_cancel(tmp_path):
    import datetime
    plan = {"id": "native-quota", "state": "paused",
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "counts": {"pending": 1}, "total": 1}
    ops = _ops(tmp_path, native=plan, quota=None)
    row = next(r for r in ops.listing()["batches"] if r["kind"] == "native")
    body = {"version": row["version"], "request_id": "native-resume-quota", "plan_id": row["native_plan"]["id"],
            "row_id": row["row_id"], "session_generation": row["session_generation"], "round": "native"}
    with pytest.raises(RuntimeError, match="quota is unknown"):
        ops.control(row["id"], "resume", body)
    assert not list((tmp_path / "state").glob("**/control.json"))
    assert ops.detail(row["id"])["available_actions"] == ["resume", "cancel"]
    cancelled = ops.control(row["id"], "cancel", {**body, "request_id": "native-cancel-after-quota"})
    assert cancelled["receipt"]["completed_steps"] == ["control_marker", "native_cancel", "save_generation"]


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_read_only_linked_batch_rejects_all_actions_without_control_writes(tmp_path, action):
    import json
    import datetime
    ops = _ops(tmp_path, native={"id": "offline-plan", "state": "running", "created": datetime.datetime.now(datetime.timezone.utc).isoformat()})
    ops.native_control_available = False
    state = tmp_path / "state/main-batch-coordinator"
    (state / "checkpoint.json").write_text(json.dumps({"updated_at": __import__("time").time(),
        "active_batch": {"number": 1, "plan_id": "offline-plan"}}), encoding="utf-8")
    row = ops.detail("main:001")
    before = list((tmp_path / "state").glob("**/*"))
    with pytest.raises(RuntimeError):
        ops.control(row["id"], action, _body(row))
    assert list((tmp_path / "state").glob("**/*")) == before


def test_failed_generation_save_leaves_only_that_step_pending(tmp_path, monkeypatch):
    ops = _ops(tmp_path)
    row = ops.detail("main:001")
    body = _body(row)
    write = ops._atomic_control_write
    inject_failure = True

    def save(path, data):
        nonlocal inject_failure
        if inject_failure and data.get("session_generation") == 1:
            inject_failure = False
            raise OSError("injected generation-save failure")
        write(path, data)

    monkeypatch.setattr(ops, "_atomic_control_write", save)
    partial = ops.control(row["id"], "pause", body)
    assert partial["ok"] is False
    assert partial["receipt"]["completed_steps"] == ["control_marker"]
    assert partial["receipt"]["failed_step"] == "save_generation"
    assert partial["receipt"]["pending_steps"] == ["save_generation"]
    assert ops.detail(row["id"])["session_generation"] == 0

    complete = ops.control(row["id"], "pause", body)
    assert complete["ok"] is True
    assert complete["receipt"]["completed_steps"] == ["control_marker", "save_generation"]
    assert complete["batch"]["session_generation"] == 1


def test_resume_fails_closed_on_unknown_quota_or_development_guard(tmp_path):
    ops = _ops(tmp_path, quota=None)
    row = ops.listing()["batches"][0]
    ops.control(row["id"], "pause", _body(row))
    paused = ops.detail(row["id"])
    with pytest.raises(RuntimeError, match="quota is unknown"):
        ops.control(row["id"], "resume", _body(paused))
    ops.quota_reader = lambda: {"remaining_percent": 90}
    ops.guard_reader = lambda: {"development_busy": True, "model_ok": True}
    with pytest.raises(RuntimeError, match="guard blocks"):
        ops.control(row["id"], "resume", _body(paused))


def test_operator_quota_decision_is_scoped_and_preserves_manual_pause(tmp_path, monkeypatch):
    import json
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import main_batch_coordinator as coordinator

    ops = _ops(tmp_path, quota=None)
    row = ops.listing()["batches"][0]
    ops.control(row["id"], "pause", _body(row))
    paused = ops.detail(row["id"])
    state_dir = tmp_path / "state/main-batch-coordinator"
    monkeypatch.setattr(coordinator, "STATE_DIR", state_dir)
    monkeypatch.setattr(coordinator, "read_quota", lambda: None)
    batch = {"number": row["batch_number"], "sha256": row["batch_sha256"]}
    marker = coordinator.cohort_control_dir(batch) / "manual-quota.json"
    marker.write_text(json.dumps({"policy": "operator_managed", "batch_sha256": "different"}))
    with pytest.raises(RuntimeError, match="quota is unknown"):
        ops.control(row["id"], "resume", _body(paused))
    marker.write_text(json.dumps({"policy": "operator_managed", "batch_sha256": batch["sha256"]}))
    quota = coordinator.batch_quota(batch)
    assert coordinator.quota_has_capacity(quota)
    assert not coordinator.quota_has_capacity(coordinator.batch_quota({**batch, "number": 2}))
    assert coordinator.coordinator_pause_reason(manual_pause=True, development_busy=False,
                                                model_ok=True, quota=quota) == "manual_pause"
    assert ops.detail(row["id"])["state"] == "paused"
    assert ops.control(row["id"], "resume", _body(paused))["ok"]


def test_batch_control_rejects_wrong_native_plan_id(tmp_path):
    import time
    ops = _ops(tmp_path, native={"id": "native-plan-1", "state": "running"})
    state = tmp_path / "state/main-batch-coordinator"
    state.mkdir(parents=True, exist_ok=True)
    (state / "checkpoint.json").write_text(__import__("json").dumps({"updated_at": time.time(),
        "active_batch": {"number": 1, "plan_id": "native-plan-1"}}))
    row = ops.listing()["batches"][0]
    body = _body(row)
    body["plan_id"] = "someone-elses-plan"
    with pytest.raises(ValueError, match="stale"):
        ops.control(row["id"], "pause", body)


def test_ad_hoc_native_plan_has_safe_controls_and_no_duplicate_registered_row(tmp_path):
    import json
    import datetime
    plan = {"id": "adhoc-1", "state": "running", "created": datetime.datetime.now(datetime.timezone.utc).isoformat(), "counts": {"running": 1, "pending": 2}, "total": 3}
    actions = []

    def native_action(action, plan_id):
        actions.append((action, plan_id))
        if action == "pause":
            plan["state"] = "paused"
        elif action == "resume":
            plan["state"] = "running"
        elif action == "cancel":
            plan["state"] = "cancelled"

    ops = _ops(tmp_path, native=plan, quota={"remaining_percent": 80})
    ops.native_action = native_action
    row = next(row for row in ops.listing()["batches"] if row["kind"] == "native")
    assert row["kind"] == "native" and row["id"] == "native:adhoc-1"
    pause_body = {"plan_id": row["native_plan"]["id"], "row_id": row["row_id"],
                  "session_generation": row["session_generation"], "round": "native",
                  "version": row["version"], "request_id": "native-pause-1"}
    paused = ops.control(row["id"], "pause", pause_body)["batch"]
    cancel_body = {"plan_id": paused["native_plan"]["id"], "row_id": paused["row_id"],
                   "session_generation": paused["session_generation"], "round": "native",
                   "version": paused["version"], "request_id": "native-cancel-1"}
    cancelling = ops.control(row["id"], "cancel", cancel_body)["batch"]
    assert cancelling["state"] == "cancelling"
    assert actions == [("pause", "adhoc-1")]
    plan["counts"]["running"] = 0
    assert ops.reconcile_native_cancel() == {"state": "cancelled", "plan_id": "adhoc-1"}
    assert actions[-1] == ("cancel", "adhoc-1")

    # If the active plan is already attached to a registered cohort, it is not
    # also exposed as an ad hoc row.
    state = tmp_path / "state/main-batch-coordinator"
    state.mkdir(parents=True, exist_ok=True)
    (state / "checkpoint.json").write_text(json.dumps({"active_batch": {
        "number": 1, "plan_id": "adhoc-1"}}), encoding="utf-8")
    assert [item["kind"] for item in ops.listing()["batches"]] == ["main"]


def test_second_round_progress_is_on_same_batch_without_blocking_next_dispatch(tmp_path):
    import json
    manifest = _manifest()
    manifest["batches"].append({"number": 2, "sha256": "batch-two", "keys": ["next:I01"],
                                "family_ids": {}, "idea_snapshots": {}})
    manifest.pop("manifest_sha256")
    manifest["manifest_sha256"] = __import__("hashlib").sha256(json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    state = tmp_path / "state/main-batch-coordinator"
    reports = tmp_path / "reports/main"
    state.mkdir(parents=True)
    reports.mkdir(parents=True)
    (state / "checkpoint.json").write_text(json.dumps({"updated_at": __import__("time").time(), "completed": {"1": {"plan_id": "p1"}},
        "next_batch": 2}), encoding="utf-8")
    eligible = {f"key{i}:I01": {"category": "first_round_pass", "first_round_passed": True}
                for i in range(9)}
    tracking = {f"key{i}:I01": {"state": "waiting_shadow_minimum_months", "retry_allowed": True}
                for i in range(3)}
    (reports / "batch-01.json").write_text(json.dumps({"manifest_sha256": manifest["manifest_sha256"],
        "screen": eligible, "second_round_tracking": tracking}), encoding="utf-8")
    ops = _ops(tmp_path)
    ops._manifest_rows = lambda: [("main", tmp_path / "docs/main.json", manifest, state, reports)]
    first, second = ops.listing()["batches"]
    assert first["state"] == "second_round_tracking"
    assert first["dispatch_terminal"] is True
    assert first["second_round"] == {"eligible": 9, "tracked": 3, "terminal": False,
        "state_counts": {"waiting_shadow_minimum_months": 3}, "state": "tracking"}
    assert second["state"] == "queued"
    assert first["available_actions"] == ["pause", "cancel"]
    paused = ops.control(first["id"], "pause", _body(first))["batch"]
    assert paused["state"] == "paused" and paused["available_actions"] == ["resume", "cancel"]
    resumed = ops.control(first["id"], "resume", _body(paused))["batch"]
    assert resumed["state"] == "second_round_tracking"

    class Coordinator:
        def managed_tick(self, *args, **kwargs):
            return {"state": "running"}

    class Tracker:
        def run_tracker(self, **kwargs):
            return 0

    scheduler = ConsoleBatchScheduler(ops, AdmissionGate(tmp_path / "operations"), repo_root=tmp_path,
        coordinator=Coordinator(), tracker=Tracker())
    assert scheduler._next_namespace()["id"] == "main:002"


def test_offline_snapshot_reads_saved_native_plan_read_only_and_disables_controls(tmp_path):
    import json
    manifest = _manifest()
    state = tmp_path / ".cache"
    plan_dir = state / "inbox"
    plan_dir.mkdir(parents=True)
    plan = {"id": "saved-plan", "state": "paused", "created": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
            "settings": {"parallel": 2}, "items": ([{"status": "done"}] * 5
                            + [{"status": "skipped"}] * 2 + [{"status": "pending"}] * 23)}
    plan_path = plan_dir / "轉換計劃.json"
    plan_path.write_text(json.dumps({"active": plan, "history": []}), encoding="utf-8")
    plan_before = plan_path.read_bytes()
    coordinator_state = state / "main-batch-coordinator"
    coordinator_state.mkdir()
    (coordinator_state / "checkpoint.json").write_text(json.dumps({"active_batch": {
        "number": 1, "plan_id": "saved-plan"}}), encoding="utf-8")
    ops = BatchOperations(repo_root=tmp_path, state_root=state, reports_root=tmp_path / "reports")
    ops._manifest_rows = lambda: [("main", tmp_path / "docs/main.json", manifest,
        coordinator_state, tmp_path / "reports/main")]
    row = ops.listing()["batches"][0]
    assert row["state"] == "paused"
    assert row["completed"] == 7 and row["total"] == 30
    assert row["control"]["available"] is False
    with pytest.raises(RuntimeError, match="控制台啟動後操作"):
        ops.control(row["id"], "resume", _body(row))
    assert plan_path.read_bytes() == plan_before


def test_offline_registered_future_cohort_controls_only_durable_markers(tmp_path):
    ops = BatchOperations(repo_root=tmp_path, state_root=tmp_path / ".cache",
                          reports_root=tmp_path / "reports")
    manifest = _manifest()
    state = tmp_path / ".cache/main-batch-coordinator"
    ops._manifest_rows = lambda: [("main", tmp_path / "docs/main.json", manifest,
        state, tmp_path / "reports/main")]
    row = ops.listing()["batches"][0]
    assert row["control"]["available"] is True
    paused = ops.control(row["id"], "pause", _body(row))["batch"]
    resumed = ops.control(row["id"], "resume", _body(paused))["batch"]
    cancelled = ops.control(row["id"], "cancel", _body(resumed))["batch"]
    cohort = state / "cohorts/batch-001/first-round"
    assert not (cohort / "PAUSE").exists()
    assert (cohort / "CANCEL").exists()
    assert cancelled["control"]["cancel_requested"]


def test_cohort_controls_are_scoped_and_native_receipt_attaches_only_to_active_batch(tmp_path):
    import hashlib
    import json
    ops = _ops(tmp_path, native={"id": "p-1", "state": "paused", "counts": {
        "done": 5, "skipped": 2, "pending": 23}})
    manifest = _manifest()
    manifest["batches"].append({"number": 2, "sha256": "second", "keys": ["c:I01"],
                                 "family_ids": {}, "idea_snapshots": {}})
    manifest.pop("manifest_sha256")
    manifest["manifest_sha256"] = hashlib.sha256(json.dumps(manifest, ensure_ascii=False,
        sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    ops._manifest_rows = lambda: [("main", tmp_path / "docs/main.json", manifest,
                                   tmp_path / "state/main-batch-coordinator", tmp_path / "reports/main")]
    state = tmp_path / "state/main-batch-coordinator"
    state.mkdir(parents=True, exist_ok=True)
    (state / "checkpoint.json").write_text(json.dumps({"active_batch": {"number": 1, "plan_id": "p-1"},
        "next_batch": 1}), encoding="utf-8")
    first, second = ops.listing()["batches"]
    assert first["active"]["plan_id"] == "p-1"
    assert first["completed"] == 7 and first["total"] == 30  # native receipt's terminal count is surfaced
    assert second["native_plan"]["id"] is None and second["active"] is None

    old_pause = state / "PAUSE"
    old_pause.write_text("legacy operator pause\n", encoding="utf-8")
    second = ops.detail(second["id"])
    ops.control(second["id"], "pause", _body(second))
    assert old_pause.read_text() == "legacy operator pause\n"
    assert not (state / "cohorts/batch-001/first-round/PAUSE").exists()
    assert (state / "cohorts/batch-002/first-round/PAUSE").exists()
    with pytest.raises(RuntimeError, match="legacy namespace pause"):
        ops.control(second["id"], "resume", _body(ops.detail(second["id"])))


def test_console_scheduler_is_singleton_joinable_and_runs_one_namespace_tick(tmp_path):
    class ManagerStub:
        state_root = tmp_path / "state"

        def listing(self):
            return {"batches": [{"id": "main:001", "namespace": "main", "state": "queued",
                                 "manifest_path": str(tmp_path / "main.json"),
                                 "manifest_sha256": "f" * 64}]}

        def _manifest_rows(self):
            return []

    class CoordinatorStub:
        calls = []

        def managed_tick(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return {"state": "running"}

    class TrackerStub:
        def run_tracker(self, **kwargs):
            return 0

    coordinator = CoordinatorStub()
    gate = AdmissionGate(tmp_path / "operations")
    scheduler = ConsoleBatchScheduler(ManagerStub(), gate, repo_root=tmp_path,
        interval_seconds=1, tracker_interval_seconds=9999,
        coordinator=coordinator, tracker=TrackerStub())
    result = scheduler.tick_once()
    assert result["coordinator"]["state"] == "running"
    assert coordinator.calls[0][0] == ("main", str(tmp_path / "main.json"))
    assert gate.status()["active_count"] == 0
    assert scheduler.start()
    duplicate = ConsoleBatchScheduler(ManagerStub(), gate, repo_root=tmp_path,
        coordinator=CoordinatorStub(), tracker=TrackerStub())
    with pytest.raises(RuntimeError, match="owns the lifecycle"):
        duplicate.start()
    scheduler.stop(timeout=3)
    assert not scheduler.status()["running"]
