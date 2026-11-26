from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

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


@pytest.mark.parametrize("facade_name, expected", [
    ("flow", FLOW_PUBLIC), ("main_batch_coordinator", COORDINATOR_PUBLIC),
])
def test_split_facades_preserve_public_names(facade_name, expected):
    if facade_name == "flow":
        facade = flow
    else:
        script = Path(__file__).resolve().parents[1] / "scripts" / "main_batch_coordinator.py"
        spec = spec_from_file_location(facade_name, script)
        facade = module_from_spec(spec)
        spec.loader.exec_module(facade)
    namespace = vars(facade)
    assert expected <= namespace.keys()
    if "__all__" in namespace:
        assert expected <= set(namespace["__all__"])
