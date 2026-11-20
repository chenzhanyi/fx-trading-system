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
    obj = BatchOperations(repo_root=tmp_path, state_root=tmp_path / "state",
                          reports_root=tmp_path / "reports",
                          native_plan=lambda: native,
                          native_action=lambda _action, _plan_id: None,
                          quota_reader=lambda: quota,
                          guard_reader=lambda: guards or {"development_busy": False, "model_ok": True})
    manifest = _manifest()
    obj._manifest_rows = lambda: [("main", tmp_path / "docs" / "main.json", manifest,
                                   tmp_path / "state" / "main-batch-coordinator",
                                   tmp_path / "reports" / "main")]
    return obj


def _body(row):
    return {"manifest_sha256": row["manifest_sha256"], "batch_number": row["batch_number"],
            "session_generation": row["session_generation"], "row_id": row["row_id"],
            "plan_id": row["native_plan"]["id"]}


def test_batch_controls_are_durable_stale_checked_and_terminal_cancel(tmp_path):
    ops = _ops(tmp_path, quota={"remaining_percent": 80})
    row = ops.listing()["batches"][0]
    body = _body(row)
    assert row["id"] == "main:001" and row["total"] == 30
    paused = ops.control(row["id"], "pause", body)["batch"]
    cohort = tmp_path / "state/main-batch-coordinator/cohorts/batch-001/first-round"
    assert paused["control"]["pause_requested"] and (cohort / "PAUSE").exists()
    with pytest.raises(ValueError, match="stale"):
        ops.control(row["id"], "resume", body)
    resumed = ops.control(row["id"], "resume", _body(paused))["batch"]
    assert not resumed["control"]["pause_requested"]
    cancelled = ops.control(row["id"], "cancel", _body(resumed))["batch"]
    assert cancelled["control"]["cancel_requested"]
    assert (cohort / "CANCEL").exists()
    with pytest.raises(ValueError, match="terminal/cancelled"):
        ops.control(row["id"], "resume", _body(cancelled))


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


def test_batch_control_rejects_wrong_native_plan_id(tmp_path):
    ops = _ops(tmp_path, native={"id": "native-plan-1", "state": "running"})
    state = tmp_path / "state/main-batch-coordinator"
    state.mkdir(parents=True)
    (state / "checkpoint.json").write_text('{"active_batch":{"number":1,"plan_id":"native-plan-1"}}')
    row = ops.listing()["batches"][0]
    body = _body(row)
    body["plan_id"] = "someone-elses-plan"
    with pytest.raises(ValueError, match="stale"):
        ops.control(row["id"], "pause", body)


def test_ad_hoc_native_plan_has_safe_controls_and_no_duplicate_registered_row(tmp_path):
    import json
    plan = {"id": "adhoc-1", "state": "running", "counts": {"running": 1, "pending": 2}, "total": 3}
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
                  "session_generation": row["session_generation"], "round": "native"}
    paused = ops.control(row["id"], "pause", pause_body)["batch"]
    cancel_body = {"plan_id": paused["native_plan"]["id"], "row_id": paused["row_id"],
                   "session_generation": paused["session_generation"], "round": "native"}
    cancelling = ops.control(row["id"], "cancel", cancel_body)["batch"]
    assert cancelling["state"] == "cancelling"
    assert actions == [("pause", "adhoc-1")]
    plan["counts"]["running"] = 0
    assert ops.reconcile_native_cancel() == {"state": "cancelled", "plan_id": "adhoc-1"}
    assert actions[-1] == ("cancel", "adhoc-1")

    # If the active plan is already attached to a registered cohort, it is not
    # also exposed as an ad hoc row.
    state = tmp_path / "state/main-batch-coordinator"
    state.mkdir(parents=True)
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
    (state / "checkpoint.json").write_text(json.dumps({"completed": {"1": {"plan_id": "p1"}},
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
    plan = {"id": "saved-plan", "state": "paused", "created": "2026-11-20T00:00:00Z",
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
