import importlib.util
import json
import pathlib
import sys
import pytest


SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "main_batch_coordinator.py"
spec = importlib.util.spec_from_file_location("main_batch_coordinator", SCRIPT)
coordinator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coordinator)


@pytest.fixture(autouse=True)
def isolate_coordinator_side_effects(monkeypatch, tmp_path):
    state_dir = tmp_path / ".cache" / "main-batch-coordinator"
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "STATE_DIR", state_dir)
    monkeypatch.setattr(coordinator, "GLOBAL_COORDINATOR_LOCK", state_dir / "global-dispatch.lock")
    monkeypatch.setattr(coordinator, "CHECKPOINT", state_dir / "checkpoint.json")
    monkeypatch.setattr(coordinator, "PAUSE_FILE", state_dir / "PAUSE")
    monkeypatch.setattr(coordinator, "REPORTS", tmp_path / "reports" / "main-batches-20261120")
    monkeypatch.setattr(coordinator, "MANIFEST", tmp_path / "manifest-fixture.json")
    monkeypatch.setattr(coordinator, "json_request",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unmocked HTTP is forbidden in tests")))
    monkeypatch.setattr(coordinator, "read_quota", lambda: None)
    monkeypatch.setattr(coordinator, "snapshot_old_ledgers",
        lambda: (_ for _ in ()).throw(AssertionError("old-ledger reads are forbidden in tests")))


def test_report_uses_locked_denominator_and_verified_freeze(monkeypatch):
    monkeypatch.setattr(coordinator, "verified_freeze",
                        lambda code: {"version": 1} if code == "A1" else None)
    manifest = {"manifest_sha256": "manifest-fixture"}
    batch = {"number": 1, "sha256": "batch-fixture", "keys": ["k1", "k2", "k3"],
             "family_ids": {"k1": "f1", "k2": "f2", "k3": "f3"},
             "idea_snapshots": {key: {"fingerprint": key, "index_symbol": "EURUSD"}
                                for key in ("k1", "k2", "k3")}}
    final = {"id": "plan-fixture", "state": "done", "items": [
        {"key": "k1", "code": "A1", "status": "done"},
        {"key": "k2", "code": "A2", "status": "skipped", "note": "prompt gap"},
        {"key": "k3", "code": None, "status": "failed", "note": "timeout"}]}
    report = coordinator.build_report(manifest, batch, final, {}, {}, [], {}, {})
    assert report["freeze_rate"] == {
        "numerator": 1, "denominator": 3,
        "basis": "凍結.json.current 與當前規則單/strategy.py SHA256 一致"}
    assert report["generation_counts"]["done"] == 1
    assert report["reason_category_counts"]["提示詞缺口"] == 1
    assert report["reason_category_counts"]["資源時限"] == 1
    markdown = coordinator.report_to_markdown(report)
    assert "已核實凍結：1/3" in markdown
    assert "四本既有影子賬本 SHA256" in markdown
    assert "k1" in markdown and "k3" in markdown


def test_volume_case_annotations_keep_original_skip_and_both_reasons(monkeypatch):
    monkeypatch.setattr(coordinator, "verified_freeze", lambda _code: None)
    manifest = {"manifest_sha256": "m"}
    keys = ["dRFLAWHhy1s:I01", "W3jXQlgGbBc:I01"]
    batch = {"number": 1, "sha256": "b", "keys": keys,
             "family_ids": {key: "f" for key in keys},
             "idea_snapshots": {key: {"fingerprint": "fp", "index_symbol": "EURUSD"} for key in keys}}
    final = {"id": "p", "state": "done", "items": [
        {"key": key, "code": None, "status": "skipped", "note": "engine gap"} for key in keys]}
    report = coordinator.build_report(manifest, batch, final, {}, {}, [], {}, {})
    assert report["second_round_native_entry"]["command"] == "python -m fx screen-holdout <family> --symbol <symbol>"
    assert "holdout" in report["second_round_native_entry"]["result_fields_reserved"]
    note = report["case_annotations"]["W3jXQlgGbBc:I01"]
    assert note["original_result_preserved"] is True
    assert "未提供計算 VWAP 所需的逐根成交量" in note["original_generation_reason"]
    assert "Level 2" in note["note"] and "不重跑" in note["note"]
    assert note["readback_evidence"]["EURUSD"]["volume"] == 11.619999885559082
    markdown = coordinator.report_to_markdown(report)
    assert "個案補註（保留原生成結論）" in markdown
    assert "XAUUSD" in markdown and "source=`archive`" in markdown


def test_verified_freeze_uses_current_hashes_not_status_label(monkeypatch, tmp_path):
    from fx.stratgen.sheet import file_sha256, sheet_sha256
    code = "FROZEN1"
    directory = tmp_path / "strategies" / code
    directory.mkdir(parents=True)
    sheet = directory / "規則單.md"
    source = directory / "strategy.py"
    sheet.write_text("## 狀態\n| 狀態 | 已凍結 |\n", encoding="utf-8")
    source.write_text("def strategy(): pass\n", encoding="utf-8")
    freeze = {"current": {"version": 1, "frozen_at": "2026-11-20T00:00:00Z",
                          "sheet_sha256": sheet_sha256(sheet), "code_sha256": file_sha256(source),
                          "screen_v2": {"classification": "A"}}}
    (directory / "凍結.json").write_text(json.dumps(freeze), encoding="utf-8")
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path)
    assert coordinator.verified_freeze(code)["version"] == 1
    source.write_text("def strategy(): return 2\n", encoding="utf-8")
    assert coordinator.verified_freeze(code) is None


def test_terminal_reason_categories_require_evidence_and_ignore_duration():
    assert coordinator.generation_failure_category({"status": "failed", "note": "服務內部錯誤",
        "generation_evidence": {"state": "error", "state_note": "服務內部錯誤"}}) == "平台缺陷"
    assert coordinator.generation_failure_category({"status": "failed", "note": "提示詞指令缺失"}) == "提示詞缺口"
    assert coordinator.generation_failure_category({"status": "skipped", "note": "耗時 576s；數據無法核實",
        "generation_evidence": {"state": "engine_gap"}}) == "材料本身"
    assert coordinator.generation_failure_category({"status": "failed", "note": "quota timeout"}) == "資源時限"
    assert coordinator.generation_failure_category({"status": "failed", "note": "finished in 576s"}) == "待核實原因"
    assert coordinator.generation_failure_category({"status": "pending"}) == "未執行/仍在運行"


def test_idle_screens_do_not_pause_generation_and_operator_screens_still_take_priority(monkeypatch):
    gen = {"queue": {"paused": False, "queued": [], "running": {}}}
    jobs = [{"code": "idle", "state": "running", "source": "automatic"}]
    replies = {"/api/gen": gen, "/api/screen/jobs": {"jobs": jobs}, "/api/inbox/plan": {"plan": None}}
    monkeypatch.setattr(coordinator, "json_request", lambda path: replies[path])
    monkeypatch.setattr(coordinator, "model_policy_ok", lambda _: True)
    monkeypatch.setattr(coordinator, "batch_quota", lambda _: {"used_percent": 5})
    assert coordinator.active_development_work() == []
    assert coordinator.wait_for_dispatch_window({"number": 1}) == {"used_percent": 5}
    assert coordinator._managed_dispatch_guard({"number": 1}) == (({"used_percent": 5}, gen), None)
    jobs.append({"code": "manual", "state": "queued"})
    assert coordinator.active_development_work() == ["manual"]
    assert coordinator._managed_dispatch_guard({"number": 1}) == (None, "development_work")


def test_quota_pause_and_resume_guards_and_dispatch_policy():
    assert coordinator.coordinator_pause_reason(manual_pause=False, development_busy=False,
        model_ok=True, quota={"used_percent": 75}) == "quota_unknown_or_below_25_percent_reserve"
    assert coordinator.coordinator_pause_reason(manual_pause=False, development_busy=False,
        model_ok=True, quota={"used_percent": 74.9}) is None
    assert coordinator.coordinator_pause_reason(manual_pause=False, development_busy=False,
        model_ok=True, quota=None) == "quota_unknown_or_below_25_percent_reserve"
    assert coordinator.coordinator_pause_reason(manual_pause=True, development_busy=False,
        model_ok=True, quota={"used_percent": 10}) == "manual_pause"
    assert coordinator.dispatch_worker("M1") == "local"
    assert coordinator.dispatch_worker("M15") == "auto"
    assert coordinator.dispatch_worker("H1") == "auto"
    freeze_evidence = {"version": 1}
    assert coordinator.strategy_verified_for_screen({"freeze": {"status": "frozen", "version": 1},
        "verify": {"passed": True, "current": True}}, freeze_evidence)
    assert not coordinator.strategy_verified_for_screen({"freeze": {"status": "frozen", "version": 1},
        "verify": {"passed": False, "current": True}}, freeze_evidence)
    active = {"plan_id": "p-own", "paused_reason": "quota_unknown_or_below_25_percent_reserve"}
    own_plan = {"id": "p-own", "state": "paused", "quota": {"active": False}}
    other_plan = {"id": "p-other", "state": "paused", "quota": {"active": False}}
    assert coordinator.may_resume_owned_plan(active, own_plan, {"used_percent": 74},
        model_ok=True, development_busy=False)
    assert not coordinator.may_resume_owned_plan(active, own_plan, {"used_percent": 75},
        model_ok=True, development_busy=False)
    assert not coordinator.may_resume_owned_plan(active, own_plan, None,
        model_ok=True, development_busy=False)
    assert not coordinator.may_resume_owned_plan(active, own_plan, {"used_percent": 10},
        model_ok=True, development_busy=True)
    assert not coordinator.may_resume_owned_plan(active, other_plan, {"used_percent": 10},
        model_ok=True, development_busy=False)
    assert not coordinator.may_resume_owned_plan(active, {**own_plan, "quota": {"active": True}},
        {"used_percent": 10}, model_ok=True, development_busy=False)
    assert not coordinator.may_resume_owned_plan({"plan_id": "p-own"}, own_plan,
        {"used_percent": 10}, model_ok=True, development_busy=False)

    # Known automatic reasons from pre-owner checkpoints remain recoverable;
    # manual or unknown pauses do not become automatic resumes.
    old_auto_pause = {"plan_id": "p-own", "paused_reason": "quota_unknown_or_below_25_percent_reserve"}
    assert coordinator.may_auto_resume_coordinator_plan(old_auto_pause, own_plan,
        {"used_percent": 10}, model_ok=True, development_busy=False)
    assert not coordinator.may_auto_resume_coordinator_plan(
        {"plan_id": "p-own", "paused_reason": "manual_pause"}, own_plan,
        {"used_percent": 10}, model_ok=True, development_busy=False)
    assert not coordinator.may_auto_resume_coordinator_plan(
        {"plan_id": "p-own", "paused_reason": "quota_unknown_or_below_25_percent_reserve",
         "pause_owner": "operator"}, own_plan, {"used_percent": 10},
        model_ok=True, development_busy=False)


def test_resume_cli_does_not_resume_old_native_quota_pause(monkeypatch):
    active = {"plan_id": "p-old"}  # No paused_reason: this coordinator did not pause it.
    plan = {"id": "p-old", "state": "paused", "quota": {"active": False}}
    routes = []
    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: {"active_batch": active})
    monkeypatch.setattr(coordinator, "json_request", lambda route: (
        routes.append(route), {"plan": plan} if route == "/api/inbox/plan" else {"settings": {}})[1])
    monkeypatch.setattr(coordinator, "read_quota", lambda: {"used_percent": 10})
    monkeypatch.setattr(coordinator, "model_policy_ok", lambda _gen: True)
    monkeypatch.setattr(coordinator, "active_development_work", lambda _own_codes=(): [])
    coordinator.resume_entrypoint()
    assert "/api/inbox/plan/resume" not in routes


def test_resume_cli_excludes_own_plan_items_from_development_busy(monkeypatch):
    active = {"plan_id": "p-own", "paused_reason": "manual_pause", "pause_owner": "operator"}
    checkpoint = {"active_batch": active}
    plan = {"id": "p-own", "state": "paused", "quota": {"active": False},
            "items": [{"code": "OWN-CODE"}]}
    routes, observed_own_codes = [], []

    def api(route, body=None):
        routes.append(route)
        if route == "/api/inbox/plan":
            return {"plan": plan}
        return {"settings": {}}

    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: checkpoint)
    monkeypatch.setattr(coordinator, "save_checkpoint", lambda _checkpoint: None)
    monkeypatch.setattr(coordinator, "json_request", api)
    monkeypatch.setattr(coordinator, "read_quota", lambda: {"used_percent": 10})
    monkeypatch.setattr(coordinator, "model_policy_ok", lambda _gen: True)
    monkeypatch.setattr(coordinator, "active_development_work",
                        lambda codes=(): (observed_own_codes.extend(codes) or []))

    coordinator.resume_entrypoint()

    assert observed_own_codes == ["OWN-CODE"]
    assert "/api/inbox/plan/resume" in routes
    assert "paused_reason" not in active
    assert "pause_owner" not in active


@pytest.mark.parametrize("quota,busy,expected_reason", [
    (None, False, "quota_unknown_or_below_25_percent_reserve"),
    ({"used_percent": 75}, False, "quota_unknown_or_below_25_percent_reserve"),
    ({"used_percent": 10}, True, "development_work"),
])
def test_resume_cli_transfers_cleared_operator_pause_to_recoverable_guard(
        monkeypatch, quota, busy, expected_reason):
    active = {"plan_id": "p-own", "paused_reason": "manual_pause", "pause_owner": "operator"}
    checkpoint = {"active_batch": active}
    plan = {"id": "p-own", "state": "paused", "quota": {"active": False}, "items": []}
    routes = []

    def api(route, body=None):
        routes.append(route)
        if route == "/api/inbox/plan":
            return {"plan": plan}
        return {"settings": {}}

    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: checkpoint)
    monkeypatch.setattr(coordinator, "save_checkpoint", lambda value: checkpoint.update(value))
    monkeypatch.setattr(coordinator, "json_request", api)
    monkeypatch.setattr(coordinator, "read_quota", lambda: quota)
    monkeypatch.setattr(coordinator, "model_policy_ok", lambda _gen: True)
    monkeypatch.setattr(coordinator, "active_development_work", lambda _own_codes=(): ["DEV"] if busy else [])

    coordinator.resume_entrypoint()

    assert "/api/inbox/plan/resume" not in routes
    assert active["paused_reason"] == expected_reason
    assert active["pause_owner"] == "coordinator"


def test_wait_reconciles_operator_pause_from_disk_without_auto_resuming(monkeypatch):
    class StopPolling(Exception):
        pass

    disk_checkpoint = {"active_batch": {"plan_id": "p-own", "paused_reason": "manual_pause",
                                         "pause_owner": "operator"}}
    plan = {"id": "p-own", "state": "paused", "quota": {"active": False}, "items": []}
    routes = []

    def api(route, body=None):
        routes.append(route)
        if route == "/api/inbox/plan":
            return {"plan": plan}
        if route == "/api/gen":
            return {"queue": {}, "settings": {}}
        if route == "/api/screen/jobs":
            return {"jobs": []}
        return {}

    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: disk_checkpoint)
    monkeypatch.setattr(coordinator, "json_request", api)
    monkeypatch.setattr(coordinator, "active_development_work", lambda _own_codes=(): [])
    monkeypatch.setattr(coordinator, "model_policy_ok", lambda _gen: True)
    monkeypatch.setattr(coordinator, "read_quota", lambda: {"used_percent": 10})
    monkeypatch.setattr(coordinator.time, "sleep", lambda _seconds: (_ for _ in ()).throw(StopPolling()))

    with pytest.raises(StopPolling):
        coordinator.wait_for_batch({}, {}, {"active_batch": {"plan_id": "p-own"}}, 1)

    assert "/api/inbox/plan/resume" not in routes
    assert disk_checkpoint["active_batch"]["pause_owner"] == "operator"


def test_wait_auto_resumes_only_its_recorded_quota_pause_after_recovery(monkeypatch):
    class StopPolling(Exception):
        pass

    checkpoint = {"active_batch": {"plan_id": "p-own"}}
    plans = [
        {"id": "p-own", "state": "running", "quota": {"active": False}, "items": []},
        {"id": "p-own", "state": "paused", "quota": {"active": False}, "items": []},
    ]
    routes, sleep_count, saved_checkpoints = [], 0, []

    def api(route, body=None):
        routes.append(route)
        if route == "/api/inbox/plan":
            plan = plans.pop(0)
            return {"plan": plan, "expected": {"plan": {"id": plan["id"], "state": plan["state"]}}}
        if route in ("/api/inbox/plan/pause", "/api/inbox/plan/resume"):
            state = "running" if route.endswith("pause") else "paused"
            assert body == {"expected": {"plan": {"id": "p-own", "state": state}}}
        if route == "/api/gen":
            return {"queue": {}, "settings": {}}
        if route == "/api/screen/jobs":
            return {"jobs": []}
        return {}

    def sleep(_seconds):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count == 2:
            raise StopPolling()

    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: checkpoint)
    def save(value):
        import copy
        saved_checkpoints.append(copy.deepcopy(value))
        checkpoint.update(value)

    monkeypatch.setattr(coordinator, "save_checkpoint", save)
    monkeypatch.setattr(coordinator, "json_request", api)
    monkeypatch.setattr(coordinator, "active_development_work", lambda _own_codes=(): [])
    monkeypatch.setattr(coordinator, "model_policy_ok", lambda _gen: True)
    quotas = iter([{"used_percent": 75}, {"used_percent": 74}])
    monkeypatch.setattr(coordinator, "read_quota", lambda: next(quotas))
    monkeypatch.setattr(coordinator.time, "sleep", sleep)

    with pytest.raises(StopPolling):
        coordinator.wait_for_batch({}, {}, checkpoint, 1)

    assert "/api/inbox/plan/pause" in routes
    assert "/api/inbox/plan/resume" in routes
    assert saved_checkpoints[0]["active_batch"]["pause_owner"] == "coordinator"
    assert saved_checkpoints[0]["active_batch"]["paused_reason"] == "quota_unknown_or_below_25_percent_reserve"
    assert "pause_owner" not in checkpoint["active_batch"]


@pytest.mark.parametrize("scope", ["namespace", "cohort"])
def test_managed_terminal_screen_wait_returns_without_holding_tick(monkeypatch, tmp_path, scope):
    checkpoint = {"active_batch": {"plan_id": "plan-1", "number": 1}}
    pause = tmp_path / "PAUSE"
    marker = pause if scope == "namespace" else tmp_path / "cohorts/batch-001/first-round/PAUSE"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("pause\n", encoding="utf-8")
    saved = []
    monkeypatch.setattr(coordinator, "PAUSE_FILE", pause)
    monkeypatch.setattr(coordinator, "STATE_DIR", tmp_path)
    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: checkpoint)
    monkeypatch.setattr(coordinator, "save_checkpoint", lambda value: saved.append(dict(value)))
    monkeypatch.setattr(coordinator, "json_request", lambda *_a, **_kw: {
        "plan": None, "last": {"id": "plan-1", "state": "done", "items": []}})
    result = coordinator.wait_for_batch({}, {"number": 1}, checkpoint, 60, one_tick=True)
    assert result["state"] == "screen_waiting"
    assert checkpoint["active_batch"]["screen_wait_reason"] == "manual_pause"
    assert saved


@pytest.mark.parametrize("state", ["done", "cancelled", "held", "waiting_for_slot"])
def test_terminal_batch_publishes_scores_before_reading_shadow_candidates(monkeypatch, tmp_path, state):
    from fx.screen import core

    checkpoint = {"active_batch": {"plan_id": "p1"}}
    batch = {"number": 1, "sha256": "b" * 64, "keys": ["key"]}
    item = {"key": "key", "code": "first", "status": "done"}
    final = {"id": "p1", "state": "cancelled" if state == "cancelled" else "done", "items": [item]}
    result = {"key": {"code": "first", "version": 1, "state": "held" if state == "held" else "already_screened",
                      "first_round_passed": False, "statistical_passed": True, "category": "screen_record_present"}}
    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: checkpoint)
    monkeypatch.setattr(coordinator, "save_checkpoint", lambda _: None)
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "STATE_DIR", tmp_path)
    monkeypatch.setattr(coordinator, "PAUSE_FILE", tmp_path / "PAUSE")
    monkeypatch.setattr(coordinator, "active_development_work", lambda: [])
    monkeypatch.setattr(coordinator, "json_request", lambda _: {"plan": None, "last": final})
    monkeypatch.setattr(coordinator, "screen_and_wait", lambda *a, **kw: (result, [], state == "waiting_for_slot"))
    monkeypatch.setattr(coordinator, "snapshot_old_ledgers", lambda: {})
    calls = []

    def publish(root, digest, versions):
        assert root == tmp_path / "strategies" and digest == batch["sha256"] and versions == {"first": 1}
        calls.append("published")
        return {"first": {"version": 1, "first_round_passed": True, "statistical_passed": True}}

    class ShadowRead(Exception):
        pass

    def read_candidates(rows, **_kwargs):
        assert rows["key"]["first_round_passed"] is (state == "done")
        if state == "done":
            assert rows["key"]["category"] == "first_round_pass"
        raise ShadowRead

    monkeypatch.setattr(core, "finalize_batch_cohorts", publish)
    monkeypatch.setattr(coordinator, "wait_for_shadow_evidence", read_candidates)
    if state == "waiting_for_slot":
        assert coordinator.wait_for_batch({}, batch, checkpoint, 1, one_tick=True)["state"] == "screen_waiting"
    else:
        with pytest.raises(ShadowRead):
            coordinator.wait_for_batch({}, batch, checkpoint, 1, one_tick=True)
    assert calls == (["published"] if state == "done" else [])


def test_terminal_material_skip_can_advance_but_pending_and_integrity_cannot():
    batch = {"keys": ["material", "ready"]}
    final = {"state": "done", "items": [
        {"key": "material", "code": None, "status": "skipped",
         "generation_evidence": {"state": "engine_gap"}},
        {"key": "ready", "code": "A1", "status": "done"}]}
    assert coordinator.terminal_hold_reason(final, batch, {"ready": {"state": "already_screened"}}) == (None, {})
    final["items"][1]["status"] = "pending"
    assert coordinator.terminal_hold_reason(final, batch, {})[0] == "有未執行或狀態未知的生成項目"
    final["items"][1]["status"] = "done"
    assert coordinator.terminal_hold_reason(final, batch,
        {"ready": {"state": "held", "category": "source_integrity_mismatch"}})[0] == "派工/來源完整性尚未核實"


@pytest.mark.parametrize(("code", "screen"), [
    (None, {"ready": {"code": "strategy_a", "version": 1, "state": "already_screened"}}),
    ("strategy_a", {}),
], ids=["missing-generation-code", "missing-screen-receipt"])
def test_completed_item_requires_both_its_strategy_code_and_screen_receipt(code, screen):
    final = {"state": "done", "items": [{"key": "ready", "code": code, "status": "done"}]}
    assert coordinator.terminal_hold_reason(final, {"keys": ["ready"]}, screen) == (
        "生成完成項目缺少篩查收據", {"screen_items_requiring_review": ["ready"]})


def test_already_screened_reuses_native_receipt_n_and_gates_without_post(monkeypatch, tmp_path):
    code = "EXIST1"
    directory = tmp_path / "strategies" / code
    directory.mkdir(parents=True)
    (directory / "流程狀態.json").write_text(json.dumps({"origin": {
        "key": "idea:I01", "family_id": "family-1", "fingerprint": "fp-1"}}), encoding="utf-8")
    (directory / "凍結.json").write_text(json.dumps({"current": {"screen_v2": {
        "family_id": "family-1", "classification": "B"}}}), encoding="utf-8")
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "verified_freeze", lambda _code: {"version": 1})
    monkeypatch.setattr(coordinator, "strategy_verified_for_screen", lambda *_a: True)
    strategy = {"version": 1, "symbol": "EURUSD", "timeframe": "M5"}
    record = {"first_round_passed": True, "statistical_passed": True, "family_n": None,
              "lineage": {"family_n": 7, "family_id": "family-1"}, "gates": {
                  "A1": {"status": "pass", "expectancy_pips": 2.3},
                  "A2": {"status": "pass", "p_value": 0.01}}, "screened_at": "2026-11-20T00:00:00Z"}
    calls = []
    def api(route, body=None):
        calls.append((route, body))
        if route == f"/api/strategies/{code}":
            return {**strategy, "freeze": {"status": "frozen", "version": 1},
                    "verify": {"passed": True, "current": True, "n_trades": 10}}
        if route == f"/api/screen/{code}/job":
            return {"id": "native-job-741", "state": "done", "version": 1,
                    "record_state": "current", "worker": "auto", "worker_requested": "auto"}
        if route == f"/api/screen/{code}":
            return {"symbol": "EURUSD", "record": record}
        raise AssertionError(f"unexpected request {route}")
    monkeypatch.setattr(coordinator, "json_request", api)
    manifest = {"plan_settings": {"parallel": 1, "max_failures": 1}}
    batch = {"family_ids": {"idea:I01": "family-1"},
             "idea_snapshots": {"idea:I01": {"fingerprint": "fp-1"}}}
    dispositions, receipts = coordinator.screen_and_wait(manifest, batch,
        [{"key": "idea:I01", "code": code, "status": "done"}], poll_seconds=1)
    row = dispositions["idea:I01"]
    assert row["job_id"] == "native-job-741"
    assert row["dispatch_worker"] == "auto"
    assert row["family_n"] == 7
    assert row["gates"] == record["gates"]
    assert receipts == []
    assert not any(route == "/api/screen/jobs" for route, _body in calls)


def test_existing_native_job_is_taken_over_and_not_redispatched(monkeypatch, tmp_path):
    code = "RUNNING1"
    directory = tmp_path / "strategies" / code
    directory.mkdir(parents=True)
    (directory / "流程狀態.json").write_text(json.dumps({"origin": {
        "key": "idea:I01", "family_id": "family-1", "fingerprint": "fp-1"}}), encoding="utf-8")
    (directory / "凍結.json").write_text(json.dumps({"current": {"screen_v2": {
        "family_id": "family-1", "classification": "B"}}}), encoding="utf-8")
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "verified_freeze", lambda _code: {"version": 1})
    monkeypatch.setattr(coordinator, "strategy_verified_for_screen", lambda *_a: True)
    strategy = {"version": 1, "symbol": "EURUSD", "timeframe": "M5"}
    record = {"first_round_passed": True, "family_n": None, "lineage": {"family_n": 4},
              "gates": {"A1": {"status": "pass"}}, "screened_at": "2026-11-20T00:00:00Z"}
    job_reads = iter([
        {"id": "native-job-812", "state": "running", "version": 1,
         "record_state": "current", "worker": "auto", "worker_requested": "auto"},
        {"id": "native-job-812", "state": "done", "version": 1,
         "record_state": "current", "worker": "auto", "worker_requested": "auto"},
    ])
    calls = []
    def api(route, body=None):
        calls.append((route, body))
        if route == f"/api/strategies/{code}":
            return {**strategy, "freeze": {"status": "frozen", "version": 1},
                    "verify": {"passed": True, "current": True, "n_trades": 10}}
        if route == f"/api/screen/{code}/job":
            return next(job_reads)
        if route == f"/api/screen/{code}":
            return {"symbol": "EURUSD", "record": record}
        raise AssertionError(f"unexpected request {route}")
    monkeypatch.setattr(coordinator, "json_request", api)
    batch = {"family_ids": {"idea:I01": "family-1"},
             "idea_snapshots": {"idea:I01": {"fingerprint": "fp-1"}}}
    dispositions, receipts = coordinator.screen_and_wait({}, batch,
        [{"key": "idea:I01", "code": code, "status": "done"}], poll_seconds=1)
    row = dispositions["idea:I01"]
    assert row["job_id"] == "native-job-812"
    assert row["dispatch_worker"] == "auto"
    assert row["family_n"] == 4
    assert row["gates"] == record["gates"]
    assert receipts == []
    assert not any(route == "/api/screen/jobs" for route, _body in calls)


@pytest.mark.parametrize(("response", "latest", "outcome"), [
    ("deferred", {}, "wait"),
    ("skipped", {"version": 1, "id": "native-receipt", "state": "skipped"}, "skipped"),
    ("skipped", {"version": 2, "id": "other-version", "state": "skipped"}, "held"),
    ("skipped", {"version": 1, "id": "old-result", "state": "done", "record_state": "stale"}, "held"),
])
def test_coordinator_reconciles_race_with_idle_dispatch(monkeypatch, tmp_path, response, latest, outcome):
    code, key = "race1", "idea:I01"
    directory = tmp_path / "strategies" / code
    directory.mkdir(parents=True)
    (directory / "流程狀態.json").write_text(json.dumps({"origin": {
        "key": key, "family_id": "family-1", "fingerprint": "fp-1"}}))
    (directory / "凍結.json").write_text(json.dumps({"current": {"screen_v2": {
        "family_id": "family-1", "classification": "A"}}}))
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path)
    monkeypatch.setattr(coordinator, "PAUSE_FILE", tmp_path / "PAUSE")
    monkeypatch.setattr(coordinator, "active_development_work", lambda: [])
    monkeypatch.setattr(coordinator, "verified_freeze", lambda _: {"version": 1})
    monkeypatch.setattr(coordinator, "strategy_verified_for_screen", lambda *_: True)
    posts = []

    def api(route, body=None):
        if route == f"/api/strategies/{code}":
            return {"version": 1, "timeframe": "H1", "symbol": "EURUSD"}
        if route == f"/api/screen/{code}/job":
            return latest if posts else {"version": 1, "state": "idle", "eligible": True}
        assert route == "/api/screen/jobs" and body["only_new"] is True
        assert body["items"] == [{"code": code, "version": 1}]
        posts.append(body)
        return {"jobs": [], "rejected": [{"code": code, "status": response}]}

    monkeypatch.setattr(coordinator, "json_request", api)
    batch = {"family_ids": {key: "family-1"}, "idea_snapshots": {key: {"fingerprint": "fp-1"}}}
    result, receipts, pending = coordinator.screen_and_wait(
        {}, batch, [{"key": key, "code": code, "status": "done"}], poll_seconds=1, one_tick=True)
    assert len(posts) == 1
    if outcome == "wait":
        assert pending and not result and not receipts
    else:
        assert not pending and result[key]["state"] == outcome
        if outcome == "skipped":
            assert result[key]["job_id"] == "native-receipt"


@pytest.fixture
def formal_cohort(monkeypatch, tmp_path):
    from types import SimpleNamespace

    codes = ("tunable", "fixed")
    batch = {"number": 1, "sha256": "e" * 64, "keys": list(codes),
             "family_ids": {c: f"family-{c}" for c in codes},
             "idea_snapshots": {c: {"fingerprint": f"source-{c}"} for c in codes}}
    items = [{"key": c, "code": c, "status": "done"} for c in codes]
    site = SimpleNamespace(batch=batch, items=items, jobs={}, records={}, posts=[], scored_reads=[], freezes={})
    for code in codes:
        directory = tmp_path / "strategies" / code
        directory.mkdir(parents=True)
        (directory / "流程狀態.json").write_text(json.dumps({"origin": {
            "key": code, "family_id": batch["family_ids"][code], "fingerprint": f"source-{code}", "plan": "p1"}}))
        current = {"version": 1, "sheet_sha256": "a" * 64, "code_sha256": "b" * 64, "screen_v2": {
            "family_id": batch["family_ids"][code], "classification": "B" if code == "tunable" else "A"}}
        site.freezes[code] = current
        (directory / "凍結.json").write_text(json.dumps({"current": current, "history": [current]}))
        site.jobs[code] = {"code": code, "version": 1, "state": "idle", "record_state": "none", "eligible": True}
        site.records[code] = {"first_round_passed": True, "statistical_passed": True, "gates": {}}
    site.jobs["tunable"]["formal_tuning"] = {"state": "grid"}
    def request(route, body=None):
        if route == "/api/inbox/plan":
            return {"plan": None, "last": {"id": "p1", "state": "done", "items": items}}
        if route == "/api/screen/jobs":
            assert body["only_new"]
            site.posts.extend(body["items"])
            for row in body["items"]:
                site.jobs[row["code"]].update(state="queued", id="job-" + row["code"])
            return {"jobs": [site.jobs[row["code"]].copy() for row in body["items"]], "rejected": []}
        code = route.split("/")[3]
        if route == f"/api/strategies/{code}":
            version = site.freezes[code]["version"]
            return {"version": version, "timeframe": "H1", "symbol": "EURUSD", "freeze": {"status": "frozen", "version": version},
                    "verify": {"passed": True, "current": True, "n_trades": 40}}
        if route == f"/api/screen/{code}/job":
            return site.jobs[code].copy()
        if route == f"/api/screen/{code}":
            site.scored_reads.append(code)
            return {"symbol": "EURUSD", "record": site.records[code]}
        raise AssertionError(route)
    monkeypatch.setattr(coordinator, "json_request", request)
    monkeypatch.setattr(coordinator, "active_development_work", lambda: [])
    monkeypatch.setattr(coordinator, "verified_freeze", lambda code: site.freezes[code])
    return site


@pytest.mark.parametrize("initial", ["grid", "review"])
def test_waiting_for_formal_tuning_dispatches_peer_and_resumes_without_republishing(
        formal_cohort, monkeypatch, tmp_path, initial):
    site = formal_cohort
    site.jobs["tunable"]["formal_tuning"] = {"state": initial}
    cp = {"active_batch": {"plan_id": "p1"}}
    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: cp)
    monkeypatch.setattr(coordinator, "save_checkpoint", lambda _: None)
    monkeypatch.setattr(coordinator, "snapshot_old_ledgers", lambda: {})
    published = []
    monkeypatch.setattr(coordinator._screening, "finalize_batch_results",
                        lambda _, digest, rows: published.append({key: row["version"] for key, row in rows.items()}))
    class Checked(Exception):
        pass
    def completed(rows, **_kw):
        assert set(rows) == {"fixed", "tunable"} and all(r["state"] == "already_screened" for r in rows.values())
        raise Checked
    monkeypatch.setattr(coordinator, "wait_for_shadow_evidence", completed)
    def tick():
        return coordinator.wait_for_batch({}, site.batch, cp, 1, one_tick=True)
    assert tick()["state"] == "screen_waiting"
    assert site.posts == [{"code": "fixed", "version": 1}] and not published
    site.jobs["fixed"].update(state="done", record_state="current", record_version=1)
    site.jobs["tunable"].update(formal_tuning={"state": "paused"})
    assert tick()["state"] == "screen_waiting" and not published
    selected_version = 2 if initial == "grid" else 1
    source = site.freezes["tunable"]
    selected = {**source, "version": selected_version}
    if selected_version == 2:
        selected.update(sheet_sha256="c" * 64, code_sha256="d" * 64)
        (tmp_path / "strategies/tunable/凍結.json").write_text(json.dumps({"current": selected, "history": [source, selected]}))
    site.freezes["tunable"] = selected
    site.jobs["tunable"].update(formal_tuning={"state": "screen"}, state="queued", version=selected_version, id="from-tuning")
    assert tick()["state"] == "screen_waiting" and not published
    site.jobs["tunable"].update(formal_tuning={"state": "done"}, state="running")
    assert tick()["state"] == "screen_waiting" and not published
    site.jobs["tunable"].update(state="done", record_state="current", record_version=selected_version)
    with pytest.raises(Checked):
        tick()
    assert published == [{"tunable": selected_version, "fixed": 1}]
    assert site.posts == [{"code": "fixed", "version": 1}]


def test_blocking_coordinator_waits_for_review_without_repeating_peer_dispatch(formal_cohort, monkeypatch):
    site = formal_cohort
    site.jobs["tunable"]["formal_tuning"] = {"state": "review"}
    ticks = []
    def advance(_seconds):
        assert len(ticks) < 2, "coordinator did not observe the finished job"
        if not ticks:
            site.jobs["fixed"].update(state="done", record_state="current")
        else:
            site.jobs["tunable"].update(formal_tuning={"state": "done"}, state="done", record_state="current")
        ticks.append(1)
    monkeypatch.setattr(coordinator.time, "sleep", advance)
    rows, receipts = coordinator.screen_and_wait({}, site.batch, site.items, 1, plan_id="p1")
    assert rows["tunable"]["state"] == "already_screened" and rows["fixed"]["state"] == "done"
    assert site.posts == [{"code": "fixed", "version": 1}] and len(receipts) == 1


def test_deferred_workstation_group_does_not_block_other_worker_group(formal_cohort, monkeypatch):
    site = formal_cohort
    site.jobs["tunable"]["formal_tuning"] = {"state": "done"}
    original = coordinator.json_request
    deferred = []
    def dispatch(route, body=None):
        if route == "/api/strategies/tunable":
            return {**original(route), "timeframe": "M1"}
        if route == "/api/screen/jobs" and body["worker"] == "local":
            deferred.extend(body["items"])
            return {"jobs": [], "rejected": [{"code": "tunable", "status": "deferred"}]}
        return original(route, body)
    monkeypatch.setattr(coordinator, "json_request", dispatch)
    _, receipts, waiting = coordinator.screen_and_wait({}, site.batch, site.items, 1, one_tick=True, plan_id="p1")
    assert waiting and deferred == [{"code": "tunable", "version": 1}]
    assert site.posts == [{"code": "fixed", "version": 1}] and len(receipts) == 1


@pytest.mark.parametrize(("tuning", "native", "record", "marker", "outcome"), [
    ("held", "idle", "none", True, "waiting"),
    ("paused", "idle", "none", False, "waiting"),
    ("review", "running", "current", False, "waiting"),
    ("held", "done", "current", False, "tuning_requires_attention"),
    ("held", "running", "current", True, "tuning_requires_attention"),
    ("held", "idle", "none", False, "tuning_requires_attention"),
    ("refused", "idle", "none", True, "tuning_requires_attention"),
    ("error", "done", "current", False, "tuning_requires_attention"),
    ("done", "error", "current", False, "screen_error"),
    ("first_batch_fail", "idle", "none", False, "tuning_first_batch_fail"),
])
def test_formal_tuning_holds_are_not_frozen_version_scores(formal_cohort, tuning, native, record, marker, outcome):
    site = formal_cohort
    if marker:
        pause = coordinator.cohort_control_dir(site.batch) / "PAUSE"
        pause.parent.mkdir(parents=True)
        pause.touch()
    site.jobs["tunable"].update(formal_tuning={"state": tuning, "message": "批次收據"}, state=native, record_state=record)
    batch = dict(site.batch, keys=["tunable"])
    items = site.items[:1]
    rows, receipts, pending = coordinator.screen_and_wait({}, batch, items, 1, one_tick=True, plan_id="p1")
    assert not site.posts and not site.scored_reads and not receipts
    if outcome == "waiting":
        assert pending and not rows
    elif outcome == "tuning_first_batch_fail":
        assert not pending and rows["tunable"]["first_round_passed"] is False
        assert rows["tunable"]["category"] == outcome
    else:
        row = rows["tunable"]
        assert not pending and row["state"] == "held" and row["category"] == outcome
        assert "first_round_passed" not in row and "statistical_passed" not in row
        assert coordinator.terminal_hold_reason({"state": "done", "items": items}, batch, rows)[0]


@pytest.mark.parametrize(("upgrade", "wrong_sha", "wrong_family", "running", "pending"), [
    (False, False, False, True, True), (True, False, False, True, True),
    (False, True, False, True, False), (False, False, True, True, False), (False, False, False, False, False),
])
def test_temporary_freeze_mismatch_needs_matching_live_retune(
        formal_cohort, tmp_path, monkeypatch, upgrade, wrong_sha, wrong_family, running, pending):
    site = formal_cohort
    original = site.freezes["tunable"]
    source = {k: original[k] for k in ("version", "sheet_sha256", "code_sha256")}
    if wrong_sha:
        source["code_sha256"] = "e" * 64
    if upgrade or wrong_family:
        new = {**original, "version": 2 if upgrade else 1, "code_sha256": "f" * 64,
               "screen_v2": {**original["screen_v2"], "family_id": "other" if wrong_family else "family-tunable"}}
        site.freezes["tunable"] = new
        (tmp_path / "strategies/tunable/凍結.json").write_text(json.dumps({"current": new, "history": [original, new]}))
    site.jobs["tunable"].update(formal_tuning={"state": "retune", "retune_in_progress": running, "source_freeze": source})
    monkeypatch.setattr(coordinator, "verified_freeze", lambda _: None)
    rows, _, waiting = coordinator.screen_and_wait({}, site.batch, site.items[:1], 1, one_tick=True, plan_id="p1")
    assert waiting is pending and not site.posts and not site.scored_reads
    if not pending:
        assert rows["tunable"]["state"] == "held"
        assert rows["tunable"]["category"] == ("source_integrity_mismatch" if wrong_family else "freeze_verify_mismatch")


def test_uncertain_post_reconciles_only_matching_receipt_without_resubmission(monkeypatch):
    batch = {"keys": ["k1"], "family_ids": {"k1": "f1"},
             "idea_snapshots": {"k1": {"fingerprint": "fp1"}}}
    manifest = {"plan_settings": {"auto_freeze": True}}
    candidate = {"id": "p-existing", "created": "2026-11-20T00:00:01+00:00",
                 "items": [{"key": "k1", "code": "A1"}],
                 "settings": {**coordinator.expected_plan_settings(manifest, batch),
                              "models": {role: {"model": "gpt-6.1-sol"} for role in ("sheet", "impl", "review")}}}
    responses = {"/api/inbox/plan": {"plan": None, "last": candidate},
                 "/api/gen/A1": {"origin": {"key": "k1", "family_id": "f1", "fingerprint": "fp1"}}}
    calls = []
    monkeypatch.setattr(coordinator, "json_request", lambda route: (calls.append(route), responses[route])[1])
    checkpoint = {"active_batch": {"started_at": "2026-11-20T00:00:00+00:00"}}
    found = coordinator.reconcile_uncertain_submission(manifest, batch, checkpoint)
    assert found["id"] == "p-existing"
    assert checkpoint["active_batch"]["plan_id"] == "p-existing"
    assert calls == ["/api/inbox/plan", "/api/gen/A1"]
    current = {"active_batch": {"started_at": "2026-11-20T00:00:00+00:00", "plan_model": "gpt-6.2-sol"}}
    with pytest.raises(RuntimeError, match="no matching API receipt"):
        coordinator.reconcile_uncertain_submission(manifest, batch, current)


def test_managed_tick_takes_over_checkpoint_without_posting_new_plan(monkeypatch, tmp_path):
    batch = {"number": 1, "sha256": "batch-sha", "keys": ["k1"],
             "family_ids": {"k1": "f1"}, "idea_snapshots": {"k1": {"fingerprint": "fp1"}}}
    manifest = {"manifest_sha256": "fixture-sha", "batches": [batch]}
    checkpoint = {"manifest_sha256": "fixture-sha", "next_batch": 1,
                  "active_batch": {"number": 1, "batch_sha256": "batch-sha", "plan_id": "p1",
                    "keys": ["k1"], "origin_family_ids": {"k1": "f1"}, "fingerprints": {"k1": "fp1"}},
                  "completed": {}}
    calls = []
    class Lock:
        def close(self): pass
    monkeypatch.setattr(coordinator, "configure_namespace", lambda *_args: None)
    monkeypatch.setattr(coordinator, "load_manifest", lambda: manifest)
    monkeypatch.setattr(coordinator, "load_checkpoint", lambda: checkpoint)
    monkeypatch.setattr(coordinator, "save_checkpoint", lambda _value: None)
    monkeypatch.setattr(coordinator, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(coordinator, "acquire_global_dispatch_lock", lambda **_kw: Lock())
    monkeypatch.setattr(coordinator, "verify_cot_registration_not_superseded", lambda _manifest: None)
    monkeypatch.setattr(coordinator, "verify_batch_still_eligible", lambda *_a, **_kw: {})
    monkeypatch.setattr(coordinator, "start_batch", lambda *_a: (_ for _ in ()).throw(AssertionError("must not POST")))
    def wait(*_args, **_kwargs):
        calls.append("resume-existing")
        checkpoint["completed"]["1"] = {"plan_id": "p1"}
        checkpoint["next_batch"] = 2
        checkpoint["active_batch"] = None
        return {"state": "done"}
    monkeypatch.setattr(coordinator, "wait_for_batch", wait)
    result = coordinator.managed_tick(expected_sha256="fixture-sha")
    assert result["state"] == "done"
    assert calls == ["resume-existing"]


def test_reconcile_uncertain_post_before_validating_imported_keys(monkeypatch, tmp_path):
    batch = {"number": 1, "sha256": "batch-sha", "keys": ["k1"],
             "family_ids": {"k1": "f1"},
             "idea_snapshots": {"k1": {"fingerprint": "fp1", "index_symbol": "EURUSD"}}}
    manifest = {"manifest_sha256": "fixture-sha", "batches": [batch]}
    checkpoint = {"manifest_sha256": "fixture-sha", "next_batch": 1,
        "active_batch": {"number": 1, "batch_sha256": "batch-sha", "state": "submission_uncertain",
            "started_at": "2026-11-20T00:00:00+00:00", "keys": ["k1"], "plan_model": "gpt-6.2-sol",
            "origin_family_ids": {"k1": "f1"}, "fingerprints": {"k1": "fp1"}}, "completed": {}}
    manifest["plan_settings"] = {"auto_freeze": True}
    candidate = {"id": "p-reconciled", "created": "2026-11-20T00:00:01+00:00",
        "items": [{"key": "k1", "code": "A1"}],
        "settings": {**coordinator.expected_plan_settings(manifest, batch),
                     "models": {role: {"model": "gpt-6.2-sol"} for role in ("sheet", "impl", "review")}}}
    fixtures = {"/api/inbox/plan": {"plan": None, "last": candidate},
        "/api/gen/A1": {"origin": {"key": "k1", "family_id": "f1", "fingerprint": "fp1"}}}
    calls = []
    monkeypatch.setattr(coordinator, "json_request", lambda route: (calls.append(route), fixtures[route])[1])
    monkeypatch.setattr(coordinator, "save_checkpoint", lambda _checkpoint: None)
    result = coordinator.reconcile_uncertain_submission(manifest, batch, checkpoint)
    assert result["id"] == "p-reconciled"
    assert checkpoint["active_batch"]["plan_id"] == "p-reconciled"
    assert calls == ["/api/inbox/plan", "/api/gen/A1"]


@pytest.mark.parametrize("owner_active", [False, True])
def test_legacy_run_cli_always_redirects_without_lock_or_dispatch(monkeypatch, tmp_path, owner_active):
    owner_lock = tmp_path / "console-owner.lock"
    monkeypatch.setattr(coordinator, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(coordinator, "console_owner_active", lambda: owner_active)
    monkeypatch.setattr(coordinator, "load_manifest",
        lambda: pytest.fail("legacy --run must reject before manifest dispatch work"))
    monkeypatch.setattr(sys, "argv", ["coordinator", "--run", "--manifest-sha256", "fixture-sha"])
    with pytest.raises(SystemExit) as exc:
        coordinator.main()
    assert exc.value.code == 2
    assert not owner_lock.exists()
    assert not (tmp_path / "state").exists()


def test_shadow_evidence_matches_exact_identity_and_records_source_location(monkeypatch):
    candidate = {"key": "k1", "code": "A1", "version": 3, "symbol": "EURUSD",
                 "classification": "A", "timeframe": "M15"}
    pipeline = {"config": {"id": "auto-a1-v3-eurusd", "strategy": "A1", "version": 3,
                           "symbol": "EURUSD", "source": "fxcm-live"},
                "status": {"last_bar_source": "fxcm-live", "sources_admitted": {"fxcm-live": 88},
                           "executor": "remote", "state": "running", "as_of": "2026-11-20T00:10:00Z"}}
    evidence = coordinator.match_shadow_evidence([candidate], [pipeline],
        {"auto": ["auto-a1-v3-eurusd"]}, {"assignments": {"auto-a1-v3-eurusd": "win-worker-1"}})
    row = evidence["k1"]
    assert row["state"] == "auto_enrolled"
    assert row["configured_market_source"] == "fxcm-live"
    assert row["observed_market_source"] == "fxcm-live"
    assert row["calculation_location"] == "win-worker-1"
    wrong = {**pipeline, "config": {**pipeline["config"], "version": 2}}
    unmatched = coordinator.match_shadow_evidence([candidate], [wrong], {"auto": []}, {"assignments": {}})
    assert unmatched["k1"]["state"] == "awaiting_native_scan"


def test_shadow_wait_observes_auto_pipeline_and_old_ledger_hash(monkeypatch):
    screen = {"k1": {"code": "A1", "version": 3, "symbol": "EURUSD", "category": "first_round_pass",
                      "first_round_passed": True, "screened_at": "2026-11-20T00:00:00Z"}}
    pipeline = {"config": {"id": "auto-a1-v3-eurusd", "strategy": "A1", "version": 3,
                           "symbol": "EURUSD", "source": "fxcm-live"},
                "status": {"executor": "mac", "state": "waiting"}}
    api = {"/api/shadow/_auto": {"enabled": True, "auto": ["auto-a1-v3-eurusd"], "pending": [],
                                  "skipped": [], "last_scan": "2026-11-20T00:01:00Z"},
           "/api/shadow": [pipeline], "/api/shadow/workers": {"assignments": {}}}
    monkeypatch.setattr(coordinator, "json_request", lambda route: api[route])
    monkeypatch.setattr(coordinator, "snapshot_old_ledgers", lambda: {"sha256": {"old.sqlite3": "same"}})
    result = coordinator.wait_for_shadow_evidence(screen, timeout_seconds=0,
        ledger_baseline={"sha256": {"old.sqlite3": "same"}})
    assert result["k1"]["state"] == "auto_enrolled"
    assert result["k1"]["old_ledger_unchanged_at_observation"] is True


def test_shadow_wait_records_new_pipeline_ledger_and_wal_sha_read_only(monkeypatch, tmp_path):
    import hashlib
    screen = {"k1": {"code": "A1", "version": 3, "symbol": "EURUSD", "category": "first_round_pass",
                      "first_round_passed": True, "screened_at": "2026-11-20T00:00:00Z"}}
    pipeline_id = "auto-a1-v3-eurusd"
    pipeline = {"config": {"id": pipeline_id, "strategy": "A1", "version": 3,
                            "symbol": "EURUSD", "source": "fxcm-live"},
                "status": {"executor": "mac", "state": "running"}}
    api = {"/api/shadow/_auto": {"enabled": True, "auto": [pipeline_id], "pending": [], "skipped": []},
           "/api/shadow": [pipeline], "/api/shadow/workers": {"assignments": {}}}
    monkeypatch.setattr(coordinator, "json_request", lambda route: api[route])
    monkeypatch.setattr(coordinator, "snapshot_old_ledgers", lambda: {"sha256": {"old.sqlite3": "same"}})
    directory = tmp_path / pipeline_id
    directory.mkdir()
    ledger_bytes, wal_bytes = b"new-ledger", b"new-wal"
    (directory / "ledger.sqlite3").write_bytes(ledger_bytes)
    (directory / "ledger.sqlite3-wal").write_bytes(wal_bytes)
    result = coordinator.wait_for_shadow_evidence(screen, timeout_seconds=0,
        ledger_baseline={"sha256": {"old.sqlite3": "same"}}, shadow_root=tmp_path)
    observation = result["k1"]["new_pipeline_sha_observation"]
    assert observation["stable"] is True
    assert observation["files"]["ledger.sqlite3"]["sha256"] == hashlib.sha256(ledger_bytes).hexdigest()
    assert observation["files"]["ledger.sqlite3-wal"]["sha256"] == hashlib.sha256(wal_bytes).hexdigest()
    assert (directory / "ledger.sqlite3").read_bytes() == ledger_bytes
    report = {"batch": 1, "keys": [], "shadow_evidence": result,
              "old_ledgers_before": {"sha256": {}}, "old_ledgers_after": {"sha256": {}}}
    markdown = coordinator.report_to_markdown(report)
    assert "New pipeline SHA" in markdown
    assert observation["files"]["ledger.sqlite3"]["sha256"][:12] in markdown


def test_preflight_matches_live_api_fixture_schema(monkeypatch):
    fixture = {
        "/api/inbox": {"scanned_at": "2026-11-20T00:00:00Z",
                       "counts": {"ideas_sampling_eligible": 196}},
        "/api/inbox/plan": {"plan": {"id": "p-fixture", "state": "running"}, "last": None},
        "/api/gen": {"queue": {"queued": [], "running": {}, "paused": False},
                      "settings": {"provider": "codex", "agent_roles": {
                          "sheet": "codex-astra", "impl": "codex-astra", "review": "codex-astra"},
                          "agents": {"codex-astra": {"provider": "codex", "model": "gpt-6.3-astra",
                                                     "effort": "high", "available": True}}}},
        "/api/screen/jobs": {"summary": {"running": 0}, "jobs": [], "workers": []},
    }
    monkeypatch.setattr(coordinator, "json_request", lambda route: fixture[route])
    monkeypatch.setattr(coordinator, "read_quota", lambda: {"used_percent": 20})
    snapshot = coordinator.preflight({"manifest_sha256": "fixture"})
    assert snapshot["inventory"]["eligible_counts"] == 196
    assert snapshot["plan"]["id"] == "p-fixture"
    assert snapshot["model_policy_ok"] is True
    assert snapshot["quota"]["used_percent"] == 20


def test_quota_app_server_read_failure_is_unknown(monkeypatch):
    def unavailable(*_a, **_kw):
        raise OSError("codex app-server unavailable")
    monkeypatch.setattr(coordinator.subprocess, "Popen", unavailable)
    assert coordinator.read_quota() is None
    assert not coordinator.quota_has_capacity(None)


def test_project_codex_profile_and_fallback_apply_astra_high_to_each_stage(monkeypatch, tmp_path):
    from fx.data.config import settings
    from fx.genflow import codex
    from fx.genflow.flow import Flow, GenConfig
    from fx.genflow.state import ROLES

    generation = settings()["gen"]
    flow = Flow(tmp_path / "strategies", cfg=GenConfig.from_settings(generation), log_root=tmp_path / "logs",
                symbols={}, start_workers=False)
    monkeypatch.setattr(flow, "_resolve_provider", lambda _provider, binary: binary)
    assert "codex-sol" not in flow.agent_profiles
    for agent in (None, "codex-astra"):
        flow.select_agents(dict.fromkeys(ROLES, agent))
        for role in ROLES:
            provider, binary, model, effort, selected = flow._execution(flow.root / "sample", role, None)
            assert (provider, model, effort, selected) == ("codex", "gpt-6.3-astra", "high", agent)
            argv = codex.build_argv(binary, instructions="", task="", writable=[], model=model, effort=effort, role=role)
            assert argv[argv.index("--model") + 1] == "gpt-6.3-astra"
            assert 'model_reasoning_effort="high"' in argv
    batch = {"keys": [], "family_ids": {}, "idea_snapshots": {}}
    planned = coordinator.expected_plan_settings({"plan_settings": {}}, batch)
    assert planned["models"] == {role: {"model": "gpt-6.3-astra", "effort": "high"} for role in ROLES}


def test_model_policy_accepts_only_uniform_approved_agents():
    agents = {"codex-astra": {"provider": "codex", "model": "gpt-6.3-astra", "effort": "high", "available": True},
              "codex-sol": {"provider": "codex", "model": "gpt-6.2-sol", "effort": "xhigh", "available": True},
              "claude-sonnet-high": {"provider": "claude", "model": "sonnet", "effort": "high", "available": True},
              "claude-opus": {"provider": "claude", "model": "opus", "effort": "medium", "available": True}}
    def gen(provider, roles, **over):
        return {"settings": {"provider": provider, "model": "gpt-6.3-astra", "effort": "high", "agents": {**agents, **over},
                             "agent_roles": dict(zip(("sheet", "impl", "review"), roles))}}
    assert coordinator.model_policy_ok(gen("codex", ["codex-astra"] * 3))
    assert not coordinator.model_policy_ok(gen("codex", ["codex-sol"] * 3))
    for changed in ({"model": "gpt-6.2-sol"}, {"effort": "medium"}, {"effort": None}, {"available": False}):
        assert not coordinator.model_policy_ok(gen("codex", ["codex-astra"] * 3,
            **{"codex-astra": {**agents["codex-astra"], **changed}}))
    assert coordinator.model_policy_ok(gen("claude", ["claude-sonnet-high"] * 3))
    assert not coordinator.model_policy_ok(gen("claude", ["claude-opus"] * 3))
    assert not coordinator.model_policy_ok(gen("claude", ["claude-sonnet-high", "claude-sonnet-high", "codex-astra"]))
    assert not coordinator.model_policy_ok(gen("codex", ["claude-sonnet-high"] * 3))
    assert not coordinator.model_policy_ok(gen("claude", ["claude-sonnet-high"] * 3,
        **{"claude-sonnet-high": {**agents["claude-sonnet-high"], "effort": "low"}}))
    assert coordinator.quota_has_capacity({"provider": "claude", "untracked": True})
    assert not coordinator.quota_has_capacity({"provider": "claude"})


@pytest.mark.parametrize("agent,provider,model", [
    ("codex-astra", "codex", "gpt-6.3-astra"), ("claude-sonnet-high", "claude", "sonnet"),
])
def test_batch_submits_and_reconciles_the_approved_model_and_effort(monkeypatch, agent, provider, model):
    roles = dict.fromkeys(("sheet", "impl", "review"), agent)
    profile = {"provider": provider, "model": model, "effort": "high", "available": True}
    expected = {"owner": "fixture", "queue": {"provider": provider, "roles": roles}}
    gen = {"settings": {"provider": provider, "agent_roles": roles, "agents": {agent: profile}},
           "expected": expected}
    plan = {"plan": None, "last": None, "expected": expected}
    manifest = {"manifest_sha256": "manifest", "plan_settings": {}}
    batch = {"number": 1, "sha256": "batch", "keys": ["k"], "family_ids": {"k": "f"},
             "idea_snapshots": {"k": {"fingerprint": "fp"}}}
    posts = []

    def request(route, body=None):
        if body is None:
            return {"/api/gen": gen, "/api/screen/jobs": {"jobs": []}, "/api/inbox/plan": plan}[route]
        assert route == "/api/inbox/plan"
        posts.append(body)
        plan["last"] = {"id": "p1", "items": [{"key": "k"}], "created": coordinator.now(),
                        "settings": body["settings"]}
        raise TimeoutError("reply lost")

    quota = {"provider": "claude", "untracked": True} if provider == "claude" else {"used_percent": 10}
    monkeypatch.setattr(coordinator, "json_request", request)
    monkeypatch.setattr(coordinator, "batch_quota", lambda _batch: quota)
    monkeypatch.setattr(coordinator, "verify_batch_still_eligible", lambda _batch: None)
    monkeypatch.setattr(coordinator, "snapshot_old_ledgers", lambda: {})
    checkpoint = coordinator.load_checkpoint()

    plan["expected"] = {**expected, "queue": {"provider": provider, "roles": {**roles, "review": None}}}
    with pytest.raises(RuntimeError, match="階段代理已切換"):
        coordinator.start_batch(manifest, batch, checkpoint, quota=quota, gen=gen)
    assert not posts and checkpoint["active_batch"] is None
    plan["expected"] = expected

    with pytest.raises(TimeoutError, match="reply lost"):
        coordinator.start_batch(manifest, batch, checkpoint)
    assert len(posts) == 1
    assert posts[0]["settings"]["models"] == {role: {"model": model, "effort": "high"} for role in roles}
    restored = coordinator.load_checkpoint()
    active = restored["active_batch"]
    assert (active["state"], active["plan_model"], active["plan_effort"]) == ("submission_uncertain", model, "high")
    review = plan["last"]["settings"]["models"]["review"]
    review["effort"] = "medium"
    with pytest.raises(RuntimeError, match="no matching API receipt"):
        coordinator.reconcile_uncertain_submission(manifest, batch, restored)
    review["effort"] = "high"
    assert coordinator.reconcile_uncertain_submission(manifest, batch, restored)["id"] == "p1"
    assert len(posts) == 1
