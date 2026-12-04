import collections as real_collections
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.genflow import flow


# Public namespaces at e90bc4c, including imports that supported star imports.
FLOW_PUBLIC = set("""
    AI_FILL_MARK AUTO_RETRY_STATES COPY_MAX COT_API_DOC DEMO_DIR EFFORTS Flow FlowError
    GenConfig MODEL_RE PROVIDERS Path ProcTools REVIEW_DIR ROOT SUPERSEDED_DIR SUPERSEDED_NOTE
    agents annotations check_models cl collections cx dataclass datetime field git_commit hashlib
    json math os prompts prompts_ai_fill_doc qs re resolve_claude resolve_codex review_calc sandbox
    shutil stt superseded tempfile threading time timezone
""".split())
COORDINATOR_PUBLIC = set("""
    APPROVED_GENERATION_AGENTS BASE CASE_ANNOTATIONS CHECKPOINT COALESCED_COT_PARENTS
    FOREIGN_LEDGER_WRITE FORMAL_ROOT GLOBAL_COORDINATOR_LOCK LEDGER_HALT_REASONS
    LEDGER_REVIEW_RULING LEDGER_ROOT MANIFEST NAMESPACE OLD_SHADOWS PAUSE_FILE POLL_SECONDS
    QUOTA_USED_STOP_PERCENT REPORTS ROOT SHADOW_ID_RE STATE_DIR acquire_global_dispatch_lock
    active_development_work annotations argparse build_report check_old_ledger_integrity
    checkpoint_owns_plan cohort_control_dir collections configure_namespace configured_shadow_root
    console_owner_active coordinator_pause_reason dispatch_worker dt expected_plan_settings
    family_n_from_record generation_failure_category hashlib json json_request load_checkpoint
    load_manifest main managed_tick match_shadow_evidence may_auto_resume_coordinator_plan
    may_resume_owned_plan model_policy_ok now os pathlib pause_entrypoint preflight
    quota_has_capacity re read_quota reconcile_ledger_halt reconcile_uncertain_submission
    report_to_markdown resume_entrypoint save_checkpoint screen_and_wait selectors
    shadow_candidates_from_screen snapshot_old_ledgers snapshot_shadow_pipeline_sha start_batch
    strategy_verified_for_screen subprocess sys terminal_hold_reason time urllib verified_freeze
    verify_aggregate_first_dispatch_unstarted verify_batch_still_eligible
    verify_cot_registration_not_superseded verify_main_manifest_completed wait_for_batch
    wait_for_dispatch_window wait_for_shadow_evidence write_report
""".split())


def _load_coordinator_facade():
    script = Path(__file__).resolve().parents[1] / "scripts" / "main_batch_coordinator.py"
    spec = spec_from_file_location("main_batch_coordinator_patch_test", script)
    facade = module_from_spec(spec)
    spec.loader.exec_module(facade)
    return facade


@pytest.mark.parametrize("facade_name, expected", [
    ("flow", FLOW_PUBLIC), ("main_batch_coordinator", COORDINATOR_PUBLIC),
])
def test_split_facades_preserve_public_names(facade_name, expected):
    facade = flow if facade_name == "flow" else _load_coordinator_facade()
    namespace = vars(facade)
    assert expected <= namespace.keys()
    if "__all__" in namespace:
        assert expected <= set(namespace["__all__"])


def test_flow_queue_uses_facade_flow_error(monkeypatch):
    class PatchedFlowError(flow.FlowError):
        pass

    monkeypatch.setattr(flow, "FlowError", PatchedFlowError)
    instance = flow.Flow.__new__(flow.Flow)

    with pytest.raises(PatchedFlowError, match="沒有選擇任務"):
        instance.start([])


def test_flow_queue_uses_facade_retry_states(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(flow, "AUTO_RETRY_STATES", {"custom_retry_state"})
    task_dir = tmp_path / "task-a"
    task_dir.mkdir()
    (task_dir / "流程狀態.json").write_text(json.dumps({
        "state": "custom_retry_state", "auto_retry": True, "auto_retries": 0,
    }), encoding="utf-8")
    instance = flow.Flow.__new__(flow.Flow)
    instance.root = tmp_path
    instance.paused = False

    assert instance._auto_retry_due("task-a") is True


def test_flow_read_uses_facade_function(monkeypatch, tmp_path):
    class StateProbe:
        STEPS = {}
        RULING_MODES = {}
        ACTIVE = set()

        @staticmethod
        def read(path):
            return {"code": path.name, "state": "imported"}

        @staticmethod
        def label(state):
            return "imported"

    monkeypatch.setattr(flow, "stt", StateProbe)
    monkeypatch.setattr(flow, "superseded", lambda: {"task-a": {"by": "task-b"}})
    instance = flow.Flow.__new__(flow.Flow)
    instance.actions = lambda state: {"rule": False}

    row = instance._row(tmp_path / "task-a")
    assert row["state"] == "superseded"
    assert row["state_label"] == "已被取代（→ task-b）"


def test_coordinator_policy_uses_facade_collections(monkeypatch):
    facade = _load_coordinator_facade()
    calls = []

    def counter_probe(values):
        values = list(values)
        calls.append(values)
        return real_collections.Counter(values)

    monkeypatch.setattr(facade, "collections", SimpleNamespace(Counter=counter_probe))
    monkeypatch.setattr(facade, "generation_failure_category", lambda row: "完成")
    item = {"key": "a", "code": "strategy_a", "status": "done"}
    screen = {"a": {"code": "strategy_a", "version": 1, "state": "already_screened",
                    "category": "screen_record_present", "first_round_passed": False}}
    assert facade.terminal_hold_reason(
        {"state": "done", "items": [item]}, {"keys": ["a"]}, screen
    ) == (None, {})
    assert calls == [["a"]]


def test_coordinator_policy_resolves_facade_classifier_during_call(monkeypatch):
    facade = _load_coordinator_facade()
    calls = []

    def replacement(row):
        calls.append(("replacement", row))
        return "完成"

    def initial(row):
        calls.append(("initial", row))
        monkeypatch.setattr(facade, "generation_failure_category", replacement)
        return "完成"

    monkeypatch.setattr(facade, "generation_failure_category", initial)
    rows = [{"key": "a", "code": "strategy_a", "status": "done"},
            {"key": "b", "code": "strategy_b", "status": "done"}]
    screen = {row["key"]: {"code": row["code"], "version": 1, "state": "already_screened",
                           "category": "screen_record_present", "first_round_passed": False} for row in rows}
    result = facade.terminal_hold_reason(
        {"state": "done", "items": rows}, {"keys": ["a", "b"]}, screen
    )
    assert result == (None, {})
    assert calls == [("initial", rows[0]), ("replacement", rows[1])]
