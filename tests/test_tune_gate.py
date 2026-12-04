"""B 類策略未經調優批次不能送篩；A 類與調優批次的產物不受影響。"""
from __future__ import annotations

import json

import pytest

from fx.data import config
from fx.screen.core import legacy_submission_snapshot, make_ctx, screen
from fx.screen.tune_gate import REASON, untuned_b_reason
from fx.web import api
from fx.web.api import App
from fx.web.screen_jobs import strategy_snapshot

from screen_util import CFG, SEGS, make_strategy
from test_screen_web import _row, _run_node


def _mark_b(d):
    p = d / "凍結.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["current"]["screen_v2"] = {"classification": "B"}
    p.write_text(json.dumps(data), encoding="utf-8")


def _tune_state(root, code, version, status="selected"):
    d = root.parent / ".cache" / "tune-batch" / "abc"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps({"strategies": {code: {
        "plateau": {"status": status}, "screen": {"state": "new", "version": version}}}}), encoding="utf-8")


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "strategies"
    make_strategy(r, "a_fixed")
    make_strategy(r, "b_untuned")
    _mark_b(r / "b_untuned")
    return r


def test_guard_classes(root):
    assert untuned_b_reason(root / "a_fixed", 1) is None            # A 類（沒有 B 類證據）不受影響
    assert untuned_b_reason(root / "b_untuned", 1) == REASON


def test_guard_allows_tune_batch_products(root):
    _tune_state(root, "b_untuned", 1, status="first_batch_fail")
    assert untuned_b_reason(root / "b_untuned", 1) == REASON       # 沒有高原：不放行
    _tune_state(root, "b_untuned", 2)
    assert untuned_b_reason(root / "b_untuned", 1) == REASON       # 調優批次要送的是別的版本
    _tune_state(root, "b_untuned", 1)
    assert untuned_b_reason(root / "b_untuned", 1) is None         # 高原中心＝預設值、不升版
    # 人手 retune 只在規則單留字樣：不放行
    sheet = root / "b_untuned" / "規則單.md"
    sheet.write_text(sheet.read_text(encoding="utf-8") + "\n- Q9 參數調優升版 v1→v2：改預設值\n", encoding="utf-8")
    assert untuned_b_reason(root / "b_untuned", 2) == REASON


def _git_repo(top, files):
    import subprocess
    subprocess.run(["git", "init", "-q", str(top)], check=True)
    for rel in files:
        subprocess.run(["git", "-C", str(top), "add", "--", rel], check=True)


def _retune_state(root, code, to_version, manifest="docs/m.json"):
    d = root.parent / ".cache" / "tune-batch" / "rt"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps({"manifest_path": manifest, "strategies": {code: {
        "phase": "done", "retune": {"to_version": to_version}}}}), encoding="utf-8")


def test_retune_product_needs_committed_batch(root):
    from fx.screen.tune_gate import list_tune_reason_reader

    (root.parent / "docs").mkdir()
    (root.parent / "docs" / "m.json").write_text(json.dumps({"strategies": []}))
    _retune_state(root, "b_untuned", 2)
    _git_repo(root.parent, [])
    display_reason = list_tune_reason_reader()
    assert untuned_b_reason(root / "b_untuned", 2) == REASON       # 清單未提交
    assert display_reason(root / "b_untuned", 2) == REASON
    _git_repo(root.parent, ["docs/m.json"])
    assert untuned_b_reason(root / "b_untuned", 2) is None         # 批次升版且清單已提交
    assert display_reason(root / "b_untuned", 2) is None
    assert untuned_b_reason(root / "b_untuned", 3) == REASON       # 別的版本不算


def test_manual_retune_after_first_batch_fail_stays_excluded(root):
    from fx.screen.tune_gate import EXCLUDED_REASON
    (root.parent / "docs").mkdir()
    (root.parent / "docs" / "m.json").write_text(json.dumps({"strategies": [{"code": "b_untuned", "version": 1}]}))
    d = root.parent / ".cache" / "tune-batch" / "zz"
    d.mkdir(parents=True)
    (d / "state.json").write_text(json.dumps({"manifest_path": "docs/m.json", "strategies": {
        "b_untuned": {"phase": "first_batch_fail"}}}), encoding="utf-8")
    _git_repo(root.parent, ["docs/m.json"])
    assert untuned_b_reason(root / "b_untuned", 1) == EXCLUDED_REASON


def test_job_snapshot_refuses_untuned_b(root, tmp_path):
    log = tmp_path / "v.log"
    assert REASON in strategy_snapshot(root, "b_untuned", validation_log=log)[3]
    assert REASON not in strategy_snapshot(root, "a_fixed", validation_log=log)[3]
    _tune_state(root, "b_untuned", 1)
    assert REASON not in strategy_snapshot(root, "b_untuned", validation_log=log)[3]


def test_cli_screen_refuses_even_with_rerun(root, tmp_path):
    ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1,
                   progress=lambda *_: None)
    for rerun in (False, True):
        out = screen([root / "b_untuned"], ctx=ctx, rerun=rerun, validation_log=tmp_path / "v.log",
                     rules_submission=legacy_submission_snapshot(cfg=CFG, segments=SEGS))
        assert REASON in out["refused"]["b_untuned"] and not out["records"]


def test_list_marks_untuned_b(root, tmp_path):
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path, segments=SEGS, symbols=config.symbols(),
              registry={}, strategies_dir=root)
    rows = {r["code"]: r for r in api.screen_list(app)[1]["strategies"]}
    assert rows["b_untuned"]["tune_required"] == REASON and rows["a_fixed"]["tune_required"] is None


def test_list_reuses_batch_files_per_request_and_job_checks_fresh_evidence(root, tmp_path, monkeypatch):
    from collections import Counter
    from pathlib import Path
    from fx.screen.tune_gate import EXCLUDED_REASON

    _mark_b(make_strategy(root, "b_second"))
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path, segments=SEGS, symbols=config.symbols(),
              registry={}, strategies_dir=root)
    manifest = tmp_path / "batch.json"
    state = tmp_path / ".cache" / "tune-batch" / "first" / "state.json"
    state.parent.mkdir(parents=True)
    codes = ["b_untuned", "b_second"]
    state.write_text(json.dumps({"manifest_path": manifest.name,
                                "strategies": {c: {"phase": "first_batch_fail"} for c in codes}}))
    manifest.write_text(json.dumps({"strategies": [{"code": c, "version": 1} for c in codes]}))

    reads = Counter()
    original = Path.read_text
    def counted(path, *args, **kwargs):
        if path in (state, manifest):
            reads[path] += 1
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", counted)

    def reasons():
        return {r["code"]: r["tune_required"] for r in api.screen_list(app)[1]["strategies"]}

    assert reasons() == {"a_fixed": None, "b_untuned": EXCLUDED_REASON, "b_second": EXCLUDED_REASON}
    assert reads == {state: 1, manifest: 1}
    manifest.write_text(json.dumps({"strategies": [{"code": "b_second", "version": 1}]}))
    assert reasons() == {"a_fixed": None, "b_untuned": REASON, "b_second": EXCLUDED_REASON}
    assert reads == {state: 2, manifest: 2}
    _tune_state(root, "b_untuned", 1)
    assert REASON not in strategy_snapshot(root, "b_untuned", validation_log=tmp_path / "v.log")[3]
    assert reasons() == {"a_fixed": None, "b_untuned": None, "b_second": EXCLUDED_REASON}


def test_table_filter_excludes_untuned_b(tmp_path):
    rows = [_row("a_ok"), {**_row("b_wait"), "tune_required": REASON}]
    out = _run_node(tmp_path, r"""
  out.todo = T.filterRows(ROWS, { status: "todo" }).map((r) => r.code);
  out.tune = T.filterRows(ROWS, { status: "tune" }).map((r) => r.code);
""", rows=rows)
    assert out == {"todo": ["a_ok"], "tune": ["b_wait"]}


def test_first_batch_fail_is_excluded_not_pending(root):
    from fx.screen.tune_gate import EXCLUDED_REASON
    (root.parent / "docs").mkdir()
    (root.parent / "docs" / "m.json").write_text(json.dumps({"strategies": [{"code": "b_untuned", "version": 1}]}))
    d = root.parent / ".cache" / "tune-batch" / "zz"
    d.mkdir(parents=True)
    (d / "state.json").write_text(json.dumps({"manifest_path": "docs/m.json", "strategies": {
        "b_untuned": {"phase": "first_batch_fail"}}}), encoding="utf-8")
    assert untuned_b_reason(root / "b_untuned", 1) == EXCLUDED_REASON
    assert untuned_b_reason(root / "b_untuned", 2) == REASON           # 別的版本不算
    _tune_state(root, "b_untuned", 1)                                   # 之後有高原送篩記錄：放行
    assert untuned_b_reason(root / "b_untuned", 1) is None
