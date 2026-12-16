"""release_quiesce never leaves its own pause behind (review 2026-12-06 #3)."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

from fx.operations.admission import AdmissionGate
from fx.operations.batches import BatchOperations, ConsoleBatchScheduler


class _Coordinator:
    def managed_tick(self, *_args, **_kwargs):
        return {"state": "idle"}


class _Tracker:
    def run_tracker(self, **_kwargs):
        return 0


def _setup(tmp_path, *, quota, guards, plan_id="plan-batch-7", batch_owned=True, manual_quota=False):
    actions = []
    plan = {"id": plan_id, "state": "running", "counts": {"running": 0}}

    def native_action(action, pid):
        actions.append((action, pid))
        plan["state"] = {"pause": "paused", "resume": "running"}.get(action, plan["state"])

    state = tmp_path / "runs" / "_operations"
    ops = BatchOperations(repo_root=tmp_path, state_root=state, reports_root=tmp_path / "reports",
                          native_plan=lambda: dict(plan), native_action=native_action,
                          quota_reader=quota, guard_reader=guards)
    ops._manifest_rows = lambda: []
    coordinator_dir = state / "main-batch-coordinator"
    coordinator_dir.mkdir(parents=True)
    digest = "b" * 64
    if batch_owned:
        (coordinator_dir / "checkpoint.json").write_text(json.dumps({
            "active_batch": {"number": 7, "batch_sha256": digest, "plan_id": plan_id, "state": "running"}}),
            encoding="utf-8")
    if manual_quota:
        controls = coordinator_dir / "cohorts" / "batch-007" / "first-round"
        controls.mkdir(parents=True)
        (controls / "manual-quota.json").write_text(json.dumps(
            {"batch_sha256": digest, "policy": "operator_managed"}), encoding="utf-8")
    scheduler = ConsoleBatchScheduler(ops, AdmissionGate(tmp_path / "admission"), repo_root=tmp_path,
                                      coordinator=_Coordinator(), tracker=_Tracker(), active_work=lambda: [])
    scheduler._next_namespace = lambda: None
    scheduler._track_rounds = lambda: []
    return scheduler, plan, actions, coordinator_dir


def test_release_resumes_operator_managed_batch_regardless_of_weekly_quota(tmp_path):
    scheduler, plan, actions, _ = _setup(
        tmp_path, quota=lambda: {"remaining_percent": 3},
        guards=lambda: {"development_busy": False, "model_ok": True}, manual_quota=True)
    assert scheduler.quiesce({"token": "q" * 24, "timeout_seconds": 0.5})["paused_by_quiesce"]
    released = scheduler.release_quiesce({"token": "q" * 24})
    assert released["resumed_owned_plan"] is True
    assert plan["state"] == "running" and actions[-1] == ("resume", "plan-batch-7")


def test_blocked_release_hands_a_recoverable_pause_to_the_coordinator(tmp_path):
    busy = {"value": True}
    scheduler, plan, actions, coordinator_dir = _setup(
        tmp_path, quota=lambda: {"remaining_percent": 80},
        guards=lambda: {"development_busy": busy["value"], "model_ok": True})
    scheduler.quiesce({"token": "r" * 24, "timeout_seconds": 0.5})
    released = scheduler.release_quiesce({"token": "r" * 24})
    assert released["resumed_owned_plan"] is False and plan["state"] == "paused"
    active = json.loads((coordinator_dir / "checkpoint.json").read_text())["active_batch"]
    assert active["paused_reason"] == "development_work" and active["pause_owner"] == "coordinator"
    # The coordinator's own auto-resume rule now accepts this pause once the guard clears.
    scripts = str(Path(__file__).parents[1] / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    policy = importlib.import_module("main_batch_policy")
    getter = {"checkpoint_owns_plan": policy.checkpoint_owns_plan,
              "quota_has_capacity": lambda _q: True}.get
    assert policy.may_auto_resume_coordinator_plan(active, dict(plan), {}, model_ok=True,
                                                   development_busy=False, global_getter=getter)
    record = json.loads(scheduler._quiesce_path.read_text())
    assert "resume_pending" not in record and record["resume_settled"]["outcome"] == "handed_to_coordinator"


def test_ad_hoc_plan_paused_by_quiesce_is_resumed_by_a_later_tick(tmp_path):
    quota = {"remaining_percent": 10}
    scheduler, plan, actions, _ = _setup(
        tmp_path, quota=lambda: dict(quota), guards=lambda: {"development_busy": False, "model_ok": True},
        plan_id="ad-hoc", batch_owned=False)
    scheduler.quiesce({"token": "s" * 24, "timeout_seconds": 0.5})
    released = scheduler.release_quiesce({"token": "s" * 24})
    assert released["resumed_owned_plan"] is False
    assert released["resume_pending"] == "quota_unknown_or_below_25_percent_reserve"
    assert scheduler.tick_once()["quiesce_resume"]["state"] == "resume_pending"
    assert plan["state"] == "paused"
    quota["remaining_percent"] = 60
    assert scheduler.tick_once()["quiesce_resume"]["state"] == "resumed"
    assert plan["state"] == "running" and actions[-1] == ("resume", "ad-hoc")
    assert "quiesce_resume" not in scheduler.tick_once()


def test_offline_release_waits_for_same_plan_across_maintenance_windows(tmp_path):
    scheduler, plan, actions, _ = _setup(
        tmp_path, quota=lambda: {"remaining_percent": 80},
        guards=lambda: {"development_busy": False, "model_ok": True}, batch_owned=False)
    online = True
    scheduler.manager.native_plan = lambda: dict(plan) if online else None
    scheduler._resume_plan = lambda: (online, scheduler.manager.native_plan())
    for key in ("a", "b"):
        scheduler.quiesce({"token": key * 24, "timeout_seconds": 0})
        online = False
        result = scheduler.release_quiesce({"token": key * 24})
        assert result["resume_pending"] == "generation_service_offline"
        assert scheduler.tick_once()["quiesce_resume"]["state"] == "resume_pending"
        assert actions == [("pause", plan["id"])]
    online = True
    assert scheduler.tick_once()["quiesce_resume"]["state"] == "resumed"
    assert actions == [("pause", plan["id"]), ("resume", plan["id"])]
    assert "quiesce_resume" not in scheduler.tick_once()


def test_offline_pending_resume_never_controls_a_different_plan(tmp_path):
    scheduler, plan, actions, _ = _setup(
        tmp_path, quota=lambda: {"remaining_percent": 80},
        guards=lambda: {"development_busy": False, "model_ok": True}, batch_owned=False)
    scheduler.quiesce({"token": "c" * 24, "timeout_seconds": 0})
    scheduler._resume_plan = lambda: (False, None)
    scheduler.release_quiesce({"token": "c" * 24})
    scheduler._resume_plan = lambda: (True, {"id": "replacement", "state": "paused"})
    assert scheduler.tick_once()["quiesce_resume"]["state"] == "plan_no_longer_paused"
    assert actions == [("pause", plan["id"])]
    assert "quiesce_resume" not in scheduler.tick_once()


def _plan_book(state, plans):
    (state / "inbox").mkdir(parents=True, exist_ok=True)
    (state / "inbox" / "轉換計劃.json").write_text(json.dumps({"active": None, "history": plans}),
                                               encoding="utf-8")


def test_screen_members_failure_is_scoped_to_the_affected_batch(tmp_path):
    """A mismatched batch reserves only its own items; unrelated screening keeps working."""
    state = tmp_path / ".cache"
    for name, plan_id in (("main-batch-coordinator", "plan-shared"), ("cot-main-001-aaaaaaaaaaaa-coordinator",
                                                                        "plan-shared")):
        (state / name).mkdir(parents=True)
        (state / name / "checkpoint.json").write_text(json.dumps({"active_batch": {
            "number": 1, "batch_sha256": "c" * 64, "plan_id": plan_id, "keys": ["k:1"]}}), encoding="utf-8")
    _plan_book(state, [{"id": "plan-shared", "state": "running", "items": [{"key": "k:1", "code": "yt_batch"}]},
                       {"id": "plan-other", "state": "done", "items": [{"key": "x:1", "code": "yt_unrelated"}]}])
    members = BatchOperations.screen_members(state)
    assert members["yt_batch"] is None          # reserved, never adjudicated by either batch
    assert "yt_unrelated" not in members        # ordinary screening is not halted


def test_screen_members_unreadable_checkpoint_reserves_only_generated_items(tmp_path):
    state = tmp_path / ".cache"
    (state / "main-batch-coordinator").mkdir(parents=True)
    (state / "main-batch-coordinator" / "checkpoint.json").write_text("{broken", encoding="utf-8")
    _plan_book(state, [{"id": "plan-x", "state": "done", "items": [{"key": "x:1", "code": "yt_generated"}]}])
    members = BatchOperations.screen_members(state)
    assert members == {"yt_generated": None}
