"""Only inspect historical paths. Never import the tools or start their workflows."""
import ast
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "scripts/archive"
MOVED = (
    "audit_cot_broad_symbol_mapping", "build_cot_broad_eurusd_supplement",
    "build_cot_final_supplement", "build_cot_semantic_review", "cot_capture_pre",
    "cot_sync_history", "merge_unstarted_cot_manifests", "promote_cot_unimported_exact",
    "review_cot_187_contracts", "p4_demo_acceptance",
)


@pytest.mark.parametrize("stem", MOVED)
def test_archive_keeps_project_root_and_its_helper(stem):
    path = ARCHIVE / (stem + ".py")
    assert path.is_file() and not (ROOT / "scripts" / path.name).exists()
    parsed = ast.parse(path.read_text(encoding="utf-8"))
    for item in parsed.body:
        if isinstance(item, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ROOT" for t in item.targets):
            assert isinstance(item.value, ast.Subscript)
            assert path.resolve().parents[ast.literal_eval(item.value.slice)] == ROOT
    if stem in ("build_cot_broad_eurusd_supplement", "build_cot_final_supplement"):
        relative = [n.value for n in ast.walk(parsed) if isinstance(n, ast.Constant)
                    and isinstance(n.value, str) and n.value.endswith("promote_cot_unimported_exact.py")]
        assert len(relative) == 1 and (ROOT / relative[0]).is_file()


def test_active_cot_service_and_its_helper_paths_remain_available():
    for name in ("cot_poll_live", "cot_seed_worker", "cot_sync_live_head", "cot_sync_live_worker",
                 "run_registered_cot_batches", "publish_cot_eligibility", "verify_cot_provider_evidence"):
        assert (ROOT / "scripts" / (name + ".py")).is_file()
