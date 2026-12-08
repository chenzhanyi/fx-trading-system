"""Verify registered class-B tuning evidence at the catalog, queue and CLI entry points."""
from __future__ import annotations

import json
import subprocess
from collections import Counter
import pytest

from fx.data import config
from fx.screen.core import legacy_submission_snapshot, make_ctx, screen
from fx.screen.tune_gate import EXCLUDED_REASON, REASON, list_tune_reason_reader, untuned_b_reason
from fx.web import api
from fx.web.api import App
from fx.web.screen_jobs import strategy_snapshot

from screen_util import CFG, SEGS, make_strategy, mark_tuned
from test_screen_api_jobs import idle_queue
from test_screen_web import _row, _run_node


def _mark_b(d):
    path = d / "凍結.json"
    data = json.loads(path.read_bytes())
    data["current"]["screen_v2"] = {"classification": "B"}
    path.write_text(json.dumps(data))
    return d


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "strategies"
    make_strategy(root, "a_fixed")
    _mark_b(make_strategy(root, "b_untuned"))
    return root


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgSign=false", *args], capture_output=True, text=True, check=True).stdout.strip()


def test_guard_classes_and_admission(root, tmp_path):
    d = root / "b_untuned"
    assert untuned_b_reason(root / "a_fixed", 1) is None
    assert untuned_b_reason(d, 1) == REASON
    assert REASON in strategy_snapshot(root, d.name, validation_log=tmp_path / "log")[3]
    state = mark_tuned(d)
    assert untuned_b_reason(d, 1) is None
    assert REASON not in strategy_snapshot(root, d.name, validation_log=tmp_path / "log")[3]
    (state.parent / "pause.json").write_text("{}")
    assert untuned_b_reason(d, 1) == REASON
    assert REASON in strategy_snapshot(root, d.name, validation_log=tmp_path / "log")[3]
    (state.parent / "pause.json").unlink()
    assert untuned_b_reason(d, 2) == REASON
    assert untuned_b_reason(d, 1) is None


@pytest.mark.parametrize(("path", "bad"), [
    (("manifest_path",), "docs/missing.json"), (("manifest_sha256",), "0" * 64),
    (("strategies",), []), (("strategies", "b_untuned"), "done"),
    (("strategies", "b_untuned", "plateau"), {"status": "selected"}),
    (("strategies", "b_untuned", "plateau", "params"), {"entry_hour": 9}),
    (("strategies", "b_untuned", "grid", "cases"), []),
    (("strategies", "b_untuned", "grid", "cases", 0, "baseline"), True),
    (("strategies", "b_untuned", "grid", "cases", 1, "baseline"), False),
    (("strategies", "b_untuned", "grid", "client_ref"), "other"),
    (("strategies", "b_untuned", "screen", "sheet_sha256"), "0" * 64),
    (("strategies", "b_untuned", "screen", "code_sha256"), "1" * 64),
    (("strategies", "b_untuned", "preflight", "sheet_sha256"), "0" * 64),
    (("strategies", "b_untuned", "preflight", "code_sha256"), "1" * 64),
    (("strategies", "b_untuned", "screen"), {"state": "new", "version": 1}),
    (("strategies", "b_untuned", "phase"), "done"),  # No matching screen receipt.
    (("strategies", "b_untuned", "retune"), {"from_version": 1, "to_version": 2}),
])
def test_damaged_or_unrelated_evidence_stays_blocked(root, path, bad):
    d = root / "b_untuned"
    state = mark_tuned(d)
    assert untuned_b_reason(d, 1) is None
    data = json.loads(state.read_bytes())
    dest = data
    for key in path[:-1]:
        dest = dest[key]
    dest[path[-1]] = bad
    state.write_text(json.dumps(data))
    assert untuned_b_reason(d, 1) == REASON


def test_git_staging_and_replaced_freeze_do_not_authorize_screening(root):
    d = root / "b_untuned"
    state = mark_tuned(d)
    manifest = root.parent / json.loads(state.read_bytes())["manifest_path"]
    original = manifest.read_bytes()
    manifest.write_bytes(original + b"\n")
    _git(root.parent, "add", "--", str(manifest))
    assert untuned_b_reason(d, 1) == REASON
    manifest.write_bytes(original)
    assert untuned_b_reason(d, 1) is None
    freeze = d / "凍結.json"
    raw = json.loads(freeze.read_bytes())
    raw["current"]["code_sha256"] = "1" * 64
    freeze.write_text(json.dumps(raw))
    assert untuned_b_reason(d, 1) == REASON


def test_legacy_default_selection_and_exclusion_match_freeze_at_registration(root):
    candidate = root / "b_untuned"
    mark_tuned(candidate, legacy=True)
    failed = _mark_b(make_strategy(root, "b_failed"))
    mark_tuned(failed, legacy=True, failed=True)
    assert untuned_b_reason(candidate, 1) is None
    assert untuned_b_reason(failed, 1) == EXCLUDED_REASON
    assert untuned_b_reason(failed, 2) == REASON
    for directory in (candidate, failed):
        f = directory / "凍結.json"
        raw = json.loads(f.read_bytes())
        raw["current"]["sheet_sha256"] = "f" * 64
        f.write_text(json.dumps(raw))
        assert untuned_b_reason(directory, 1) == REASON


def test_legacy_upgrade_uses_both_committed_freezes_and_selected_defaults(root):
    from fx.stratgen.sheet import file_sha256, sheet_sha256
    from fx.tuning.plateau import select_plateau_centre

    d = root / "b_untuned"
    state = mark_tuned(d, legacy=True)
    raw = json.loads(state.read_bytes())
    stage = raw["strategies"][d.name]
    code, sheet, freeze = d / "strategy.py", d / "規則單.md", d / "凍結.json"
    code.write_text(code.read_text().replace('"entry_hour": 8', '"entry_hour": 9'))
    sheet.write_text(sheet.read_text().replace("entry_hour | 8", "entry_hour | 9"))
    data = json.loads(freeze.read_bytes())
    data["current"] = dict(data["current"], version=2, sheet_sha256=sheet_sha256(sheet), code_sha256=file_sha256(code))
    data["history"].append(data["current"])
    freeze.write_text(json.dumps(data))
    _git(root.parent, "add", "--", str(d))
    _git(root.parent, "commit", "-qm", "Registered upgrade", "--", str(d))
    artifact = _git(root.parent, "rev-parse", "HEAD")
    grid = stage["grid"]
    grid["cases"][-1]["expectancy_pips"] = 5
    selected = select_plateau_centre(grid["values"], grid["cases"], default=stage["preflight"]["defaults"])
    assert selected["params"] == {"entry_hour": 9}
    stage.update(phase="done", to_version=2, plateau=selected,
                 retune={"from_version": 1, "to_version": 2, "artifact_commit": artifact},
                 screen={"state": "submitted", "version": 2, "job_id": "012345abcdef", "job_state": "queued"})
    state.write_text(json.dumps(raw))
    assert untuned_b_reason(d, 2) is None
    assert untuned_b_reason(d, 1) == REASON
    stage["retune"]["artifact_commit"] = "0" * 40
    state.write_text(json.dumps(raw))
    assert untuned_b_reason(d, 2) == REASON


def test_fixed_parameter_registration_admits_profitable_baseline_and_excludes_losing(root):
    """空核心（無可調數值參數）：基準賺錢即放行原版送篩，否則第一批不合格。"""
    d = root / "b_untuned"
    state = mark_tuned(d, fixed=True)
    stage = json.loads(state.read_bytes())["strategies"][d.name]
    assert stage["plateau"]["status"] == "selected" and stage["plateau"]["params"] == {}
    assert untuned_b_reason(d, 1) is None
    failed = _mark_b(make_strategy(root, "b_fixed_failed"))
    mark_tuned(failed, fixed=True, failed=True)
    assert untuned_b_reason(failed, 1) == EXCLUDED_REASON
    # 偽造的選定收據（成績不賺錢卻寫 selected）不能放行。
    data = json.loads(state.read_bytes())
    data["strategies"][d.name]["grid"]["cases"][0]["expectancy_pips"] = -1
    state.write_text(json.dumps(data))
    assert untuned_b_reason(d, 1) == REASON


def test_two_registered_results_do_not_choose_a_second_plan(root):
    from fx.screen.v2_rules import canonical_hash

    d = root / "b_untuned"
    state = mark_tuned(d)
    raw = json.loads(state.read_bytes())
    src = root.parent / raw["manifest_path"]
    plan = json.loads(src.read_bytes())
    plan.pop("manifest_sha256")
    plan["manifest_id"] += "-second"
    digest = canonical_hash(plan)
    plan["manifest_sha256"] = digest
    other = src.with_name("second.json")
    other.write_text(json.dumps(plan))
    _git(root.parent, "add", "--", str(other))
    _git(root.parent, "commit", "-qm", "Second plan", "--", str(other))
    raw.update(manifest_id=plan["manifest_id"], manifest_path=other.relative_to(root.parent).as_posix(), manifest_sha256=digest)
    raw["strategies"][d.name]["grid"]["client_ref"] = f"tb-{digest[:12]}-{d.name}-grid"
    state = state.parent.parent / digest[:12] / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps(raw))
    assert untuned_b_reason(d, 1) == REASON


def test_recorded_screen_requires_the_same_frozen_record(root):
    d = root / "b_untuned"
    state = mark_tuned(d)
    data = json.loads(state.read_bytes())
    stage = data["strategies"][d.name]
    stage.update(phase="done", screen={**stage["screen"], "state": "recorded", "job_state": "done"})
    state.write_text(json.dumps(data))
    assert untuned_b_reason(d, 1) == REASON
    record = json.loads((d / "凍結.json").read_bytes())["current"]
    (d / "篩選記錄.json").write_text(json.dumps(dict(record, sheet_sha256="a" * 64)))
    assert untuned_b_reason(d, 1) == REASON
    (d / "篩選記錄.json").write_text(json.dumps(record))
    assert untuned_b_reason(d, 1) is None


@pytest.mark.parametrize("generic_first", [True, False])
def test_generic_and_formal_handoffs_share_one_screen_receipt(idle_queue, generic_first):
    import yaml
    from types import SimpleNamespace
    from fx.operations.tune_batch import TuneBatchRunner
    from fx.screen import v2_rules
    from fx.web.formal_tuning import _ConsoleClient
    from test_screen_v2_core_cohort import _freeze_v2

    manager, hosts = idle_queue
    cfg = yaml.safe_load(v2_rules.DEFAULT_CONFIG.read_text())
    v2_rules.DEFAULT_CONFIG.write_text(yaml.safe_dump(dict(cfg, enabled=True)))
    d = make_strategy(manager.strategies_dir, "handoff")
    _freeze_v2(d, d.name, "B")
    root = d.parent.parent
    state = next((root / ".cache/tune-batch").glob("*/state.json"))
    plan = root / json.loads(state.read_bytes())["manifest_path"]
    client = _ConsoleClient(SimpleNamespace(app=SimpleNamespace(strategies_dir=d.parent), screen_jobs=manager))
    runner = TuneBatchRunner(plan, repo_root=root, client=client, progress=lambda _: None)
    if generic_first:
        assert len(manager.submit_available([d], hosts)) == 1
    assert runner.tick()["counts"] == {"done": 1}
    assert manager.submit_available([d], hosts) == []
    assert runner.tick()["counts"] == {"done": 1}
    jobs = manager.listing()["jobs"]
    assert len(jobs) == 1
    assert runner.state["strategies"][d.name]["screen"]["job_id"] == jobs[0]["id"]


def test_cli_screen_refuses_even_with_rerun(root, tmp_path):
    ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1,
                   progress=lambda *_: None)
    for rerun in (False, True):
        out = screen([root / "b_untuned"], ctx=ctx, rerun=rerun, validation_log=tmp_path / "v.log",
                     rules_submission=legacy_submission_snapshot(cfg=CFG, segments=SEGS))
        assert REASON in out["refused"]["b_untuned"] and not out["records"]


def test_list_reuses_batch_evidence_and_new_admission_reads_changed_receipt(root, tmp_path, monkeypatch):
    from fx.screen import tune_gate

    d = root / "b_untuned"
    other = _mark_b(make_strategy(root, "b_second"))
    state = mark_tuned(d, failed=True)
    second = mark_tuned(other)
    reads = Counter()
    original = tune_gate._read_json

    def counted(path):
        if path.name == "state.json":
            reads[path] += 1
        return original(path)

    monkeypatch.setattr(tune_gate, "_read_json", counted)
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path, segments=SEGS, symbols=config.symbols(),
              registry={}, strategies_dir=root)
    rows = {r["code"]: r["tune_required"] for r in api.screen_list(app)[1]["strategies"]}
    assert rows == {"a_fixed": None, "b_untuned": EXCLUDED_REASON, "b_second": None}
    assert reads == {state: 1, second: 1}
    for broken in ([], None, {"strategies": []}):
        second.write_text(json.dumps(broken))
        display = list_tune_reason_reader()
        assert display(other, 1) == REASON
        assert display(d, 1) == EXCLUDED_REASON
    assert REASON in strategy_snapshot(root, other.name, validation_log=tmp_path / "v.log")[3]


def test_table_filter_excludes_untuned_b(tmp_path):
    rows = [_row("a_ok"), {**_row("b_wait"), "tune_required": REASON}]
    out = _run_node(tmp_path, r"""
  out.todo = T.filterRows(ROWS, { status: "todo" }).map((r) => r.code);
  out.tune = T.filterRows(ROWS, { status: "tune" }).map((r) => r.code);
""", rows=rows)
    assert out == {"todo": ["a_ok"], "tune": ["b_wait"]}
