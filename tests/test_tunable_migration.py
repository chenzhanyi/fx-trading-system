"""用戶 2026-12-08 裁定「調參是每個策略必經的一步」：新生成一律有可調參數、篩選不再收參數全固定（A 類）、
舊 A 類經生成流程自動轉成可調參數版本（只改允許範圍與 RANGES，預設值下成交逐筆相同）。全部在副本上做。"""
import json
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fx.data import config
from fx.screen.v2_lineage import LineageError, LineageLedger
from fx.stratgen.freeze import freeze, freeze_status, read_freeze
from fx.stratgen.lint import NO_TUNABLE_MSG, lint
from fx.stratgen.sheet import parse
from fx.stratgen.tunable import (TunableRefused, add_ranges_source, candidate_reason, check_proposal, convert,
                                 declared_migration)
from fx.stratgen.verify import verify
from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo, edit, errs, warns

M1 = random_walk_m1(start="2024-03-01", days=5, seed=21)
FIXED_ROWS = {"fast": "2–20", "slow": "21–100", "atr_n": "5–50", "atr_mult": "0.5–5.0", "rr": "0.5–5.0"}
H1, H2 = "1" * 64, "2" * 64
FIXED_RANGES = 'RANGES = {"fast": (10, 10), "slow": (30, 30), "atr_n": (14, 14), "atr_mult": (2.0, 2.0), "rr": (2.0, 2.0)}'


def synth_verify(d, start=None, end=None, lint_report=None):
    return verify(d, "2024-03-04", "2024-03-06", m1=M1, segments=SYNTH_TUNE, spec=config.symbol("EURUSD"),
                  lint_report=lint_report, progress=lambda *_: None)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def make_fixed(d: Path) -> None:
    """示例策略改成參數全固定（舊 A 類的樣子）：允許範圍全寫「固定」、strategy.py 的 RANGES 收成單點。"""
    for name, rng in FIXED_ROWS.items():
        edit(d, f"| {rng} |", "| 固定 |")
    src = (d / "strategy.py").read_text(encoding="utf-8")
    src = re.sub(r"^RANGES = \{.*\}$", FIXED_RANGES, src, count=1, flags=re.M)
    (d / "strategy.py").write_text(src, encoding="utf-8")


# ── 新生成：lint 要求至少一個可調數字參數 ──
def test_lint_s20_errors_on_draft_without_tunable_parameter(tmp_path):
    d = copy_demo(tmp_path)
    assert not errs(lint(d), "S20")
    make_fixed(d)
    rep = lint(d)
    assert errs(rep, "S20") == [NO_TUNABLE_MSG]
    edit(d, "| fast | 10 | 固定 |", "| fast | 10 | 5–15 |")
    assert not errs(lint(d), "S20")


def test_lint_s20_is_only_a_warning_on_frozen_sheet(tmp_path):
    d = copy_demo(tmp_path)
    make_fixed(d)
    edit(d, "| 狀態 | 草稿 |", "| 狀態 | 已凍結 |")
    rep = lint(d)
    assert not errs(rep, "S20") and warns(rep, "S20") == [NO_TUNABLE_MSG]


def test_prompts_and_docs_require_ranges():
    from fx.genflow import prompts
    task = prompts.task_sheet("x", "EURUSD", None, ["01-原始說明.md"])
    assert prompts.PARAM_RANGE_RULE in task
    assert prompts.PARAM_RANGE_RULE in prompts.task_ai_fill("x", "裁定.md", None, "2026-12-08")
    sheet_prompt = prompts.system_prompt("sheet")
    assert "調參是每個策略必經的一步" in sheet_prompt
    template = prompts.TEMPLATE_DOC.read_text(encoding="utf-8")
    assert "調參是每個策略必經的一步" in template and "作者定死、不打算調的數也進參數表，允許範圍寫「固定」" not in template


# ── 範圍提案與 RANGES 改寫 ──
def test_check_proposal_rules(tmp_path):
    d = copy_demo(tmp_path)
    make_fixed(d)
    sheet = parse(d / "規則單.md")
    out = check_proposal(sheet, {"fast": "5–15", "atr_mult": "1.0 – 3.0", "rr": "固定"})
    assert out == {"fast": {"range": "5–15", "bounds": (5, 15)},
                   "atr_mult": {"range": "1.0–3.0", "bounds": (1.0, 3.0)}}
    for bad, msg in (({"fast": "11–15"}, "預設值"), ({"fast": "15–5"}, "小於"),
                     ({"nope": "1–2"}, "不在參數表"), ({"fast": "5-15"}, "格式"), ({"rr": "固定"}, "至少"),
                     ({}, "沒有收到")):
        with pytest.raises(TunableRefused, match=msg):
            check_proposal(sheet, bad)
    # 預設值寫成整數、範圍給小數（如盈虧比 2 → 1.5–3.0）：按小數參數處理，不再拒收（12-08 實跑 22 份因此卡住）。
    assert check_proposal(sheet, {"fast": "5.5–15"}) == {
        "fast": {"range": "5.5–15.0", "bounds": (5.5, 15.0), "float_default": 10.0}}
    edit(d, "| fast | 10 | 固定 |", "| fast | 10 | 5–15 |")
    with pytest.raises(TunableRefused, match="不是「固定」"):
        check_proposal(parse(d / "規則單.md"), {"fast": "4–16"})


def test_add_ranges_source_keeps_defaults_and_other_bytes():
    src = 'import math\nDEFAULTS = {"a": 1, "b": 2.0}\n\n\nclass Strategy:\n    pass\n'
    out = add_ranges_source(src, {"a": (1, 5)})
    assert out == src.replace('DEFAULTS = {"a": 1, "b": 2.0}\n', 'DEFAULTS = {"a": 1, "b": 2.0}\nRANGES = {\'a\': (1, 5)}\n')
    merged = add_ranges_source('DEFAULTS = {"a": 1, "b": 2.0}\nRANGES = {"a": (0, 3)}\nX = 1\n', {"b": (1.0, 3.0)})
    assert merged.endswith("X = 1\n") and "RANGES = {'a': (0, 3), 'b': (1.0, 3.0)}" in merged


# ── 篩選端：任何入口遇到 A 類都改標「待轉調參」 ──
def _write_freeze(d: Path, classification: str):
    current = {"version": 1, "sheet_sha256": H1, "code_sha256": H2,
               "screen_v2": {"family_id": "fam", "classification": classification}}
    d.mkdir(parents=True, exist_ok=True)
    (d / "凍結.json").write_text(json.dumps({"current": current, "history": [current]}), encoding="utf-8")


def test_tune_gate_marks_class_a_for_conversion(tmp_path):
    from fx.screen import tune_gate
    d = tmp_path / "strategies" / "a_i01"
    _write_freeze(d, "A")
    assert tune_gate.untuned_b_reason(d, 1) == tune_gate.CONVERT_REASON
    assert tune_gate.CONVERT_LABEL in tune_gate.CONVERT_REASON and "/api" not in tune_gate.CONVERT_REASON


def _mark(d, classification):
    path = d / "凍結.json"
    data = json.loads(path.read_bytes())
    data["current"]["screen_v2"] = {"classification": classification}
    path.write_text(json.dumps(data))
    return d


def test_every_screen_entry_refuses_class_a(tmp_path):
    """命令列（含 rerun）、送篩／自動派工共用的 strategy_snapshot、篩選列表都把 A 類標成待轉調參。"""
    from fx.screen.core import legacy_submission_snapshot, make_ctx, screen
    from fx.screen.tune_gate import CONVERT_REASON
    from fx.web import api
    from fx.web.api import App
    from fx.web.screen_jobs import strategy_snapshot
    from screen_util import CFG, SEGS, make_strategy
    root = tmp_path / "strategies"
    a = _mark(make_strategy(root, "a_fixed"), "A")
    ctx = make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1,
                   progress=lambda *_: None)
    for rerun in (False, True):
        out = screen([a], ctx=ctx, rerun=rerun, validation_log=tmp_path / "v.log",
                     rules_submission=legacy_submission_snapshot(cfg=CFG, segments=SEGS))
        assert CONVERT_REASON in out["refused"]["a_fixed"] and not out["records"]
    assert CONVERT_REASON in strategy_snapshot(root, a.name, validation_log=tmp_path / "log")[3]
    app = App(runs_dir=tmp_path / "runs", data_dir=tmp_path, segments=SEGS, symbols=config.symbols(),
              registry={}, strategies_dir=root)
    row = next(r for r in api.screen_list(app)[1]["strategies"] if r["code"] == "a_fixed")
    assert row["tune_convert"] is True and row["tune_excluded"] is False and row["tune_required"] == CONVERT_REASON


def test_table_filter_separates_conversion(tmp_path):
    from fx.screen.tune_gate import CONVERT_REASON, REASON
    from test_screen_web import _row, _run_node
    rows = [_row("a_ok"), {**_row("b_wait"), "tune_required": REASON},
            {**_row("a_conv"), "tune_required": CONVERT_REASON, "tune_convert": True}]
    out = _run_node(tmp_path, r"""
  out.todo = T.filterRows(ROWS, { status: "todo" }).map((r) => r.code);
  out.tune = T.filterRows(ROWS, { status: "tune" }).map((r) => r.code);
  out.convert = T.filterRows(ROWS, { status: "convert" }).map((r) => r.code);
""", rows=rows)
    assert out == {"todo": ["a_ok"], "tune": ["b_wait"], "convert": ["a_conv"]}


# ── 家族帳本：A→B 遷移、封存舊版、不計升版次數 ──
FAMILY_SOURCE = {"references": [{"uri": "original-idea:alpha", "sha256": H1}],
                 "source_type": "generated_original_idea", "family_id": "alpha"}
A_EVIDENCE = {"fixed_parameters": True, "no_result_driven_edits": True,
              "references": [{"uri": "rule-sheet:alpha", "sha256": H2}]}


def test_ledger_migration_flips_family_and_seals_old_versions(tmp_path):
    from fx.screen.v2_rules import snapshot_for_submission
    db = LineageLedger(tmp_path / "family.sqlite3")
    fp = {"sheet_sha256": H1, "code_sha256": H2}
    db.register_family("EURUSD", "alpha", "A", FAMILY_SOURCE, version_evidence=A_EVIDENCE,
                       strategy_code="alpha_i01", version_id="alpha_i01:v1", freeze_fingerprints=fp)
    snap = snapshot_for_submission()
    db.reserve_first_round("EURUSD", "alpha", "alpha_i01:v1", "r1", fp, snap)
    intent_evidence = {**A_EVIDENCE, "upgrade_declaration": {"reason_doc": "x"}}
    intent = db.migrate_to_tunable("EURUSD", "alpha", from_version_id="alpha_i01:v1", to_version_id="alpha_i01:v2",
                                   strategy_code="alpha_i01", freeze_fingerprints=fp, version_evidence=A_EVIDENCE,
                                   rationale="流程遷移", tested_variant="只改範圍", source_evidence=intent_evidence,
                                   validation_seen=True, detail={"why": "test"})
    family = db.get_family("EURUSD", "alpha")
    assert family["classification"] == "B" and family["upgrades"] == 0 and intent["bound"] == 0
    assert db.sealed_versions("EURUSD", "alpha") == {"alpha_i01:v1"}
    assert db.validation_exposure("EURUSD", "alpha")["validation_seen_in_a1_nine_year"] is True
    # 同家族另一個從未送篩的 A 版本：補登記並單獨封存；重跑冪等。
    fp3 = {"sheet_sha256": "3" * 64, "code_sha256": "4" * 64}
    for _ in range(2):
        db.migrate_to_tunable("EURUSD", "alpha", from_version_id="alpha_i03:v1", to_version_id="alpha_i03:v2",
                              strategy_code="alpha_i03", freeze_fingerprints=fp3, version_evidence=A_EVIDENCE,
                              rationale="流程遷移", tested_variant="只改範圍", source_evidence=intent_evidence,
                              validation_seen=False, detail={})
    assert db.sealed_versions("EURUSD", "alpha") == {"alpha_i01:v1", "alpha_i03:v1"}
    assert db.get_family("EURUSD", "alpha")["upgrades"] == 0
    with pytest.raises(LineageError, match="immutable"):
        db.migrate_to_tunable("EURUSD", "alpha", from_version_id="alpha_i01:v1", to_version_id="alpha_i01:v2",
                              strategy_code="alpha_i01", freeze_fingerprints=fp, version_evidence=A_EVIDENCE,
                              rationale="另一個理由", tested_variant="只改範圍", source_evidence=intent_evidence,
                              validation_seen=True, detail={"why": "test"})
    # 封存的舊版不佔第一輪三個版本的名額。
    for i, version in enumerate(("alpha_i09:v1", "alpha_i10:v1", "alpha_i11:v1")):
        with sqlite3.connect(tmp_path / "family.sqlite3") as con:
            con.execute("INSERT INTO versions(symbol,family_id,version_id,sequence,strategy_code,freeze_fingerprints,source_evidence) VALUES(?,?,?,?,?,?,?)",
                        ("EURUSD", "alpha", version, 10 + i, version.split(":")[0], json.dumps(fp, separators=(",", ":"), sort_keys=True), "{}"))
        db.reserve_first_round("EURUSD", "alpha", version, f"r-{i}", fp, snap)
    assert db.first_round_reservation("EURUSD", "alpha", "alpha_i11:v1") is not None


def test_plain_b_family_cannot_be_migrated(tmp_path):
    db = LineageLedger(tmp_path / "family.sqlite3")
    fp = {"sheet_sha256": H1, "code_sha256": H2}
    db.register_family("EURUSD", "beta", "B", FAMILY_SOURCE | {"family_id": "beta"},
                       version_evidence={"tunable_parameters": True, "references": A_EVIDENCE["references"]},
                       strategy_code="beta_i01", version_id="beta_i01:v1", freeze_fingerprints=fp)
    with pytest.raises(LineageError, match="already class B"):
        db.migrate_to_tunable("EURUSD", "beta", from_version_id="beta_i01:v1", to_version_id="beta_i01:v2",
                              strategy_code="beta_i01", freeze_fingerprints=fp, version_evidence=A_EVIDENCE,
                              rationale="r", tested_variant="t", source_evidence=A_EVIDENCE,
                              validation_seen=False, detail={})


# ── 端到端：舊 A 類（曾送篩、A1 九年評估已看過驗證段）轉成可調參數 ──
@pytest.fixture
def a_repo(tmp_path, monkeypatch):
    return _build_a_repo(tmp_path, monkeypatch)


@pytest.fixture
def a_repo_int_rr(tmp_path, monkeypatch):
    """rr 的預設值寫成整數 2（舊 A 類常見：盈虧比、倍數寫成整數）。"""
    return _build_a_repo(tmp_path, monkeypatch, int_rr=True)


def _build_a_repo(tmp_path, monkeypatch, int_rr=False):
    root = tmp_path / "repo"
    d = copy_demo(root / "strategies", "alpha_i01")
    make_fixed(d)
    if int_rr:
        edit(d, "| rr | 2.0 | 固定 |", "| rr | 2 | 固定 |")
        src = (d / "strategy.py").read_text(encoding="utf-8")
        src = src.replace('"rr": 2.0}', '"rr": 2}', 1).replace('"rr": (2.0, 2.0)}', '"rr": (2, 2)}', 1)
        (d / "strategy.py").write_text(src, encoding="utf-8")
    shutil.copy(d / "來源" / "01-內置示例策略說明.md", d / "來源" / "01-原始說明.md")
    rep = lint(d)
    rep.issues = [i for i in rep.issues if i.check != "S20"]     # 舊 A 類是 12-08 規則之前凍結的
    assert synth_verify(d, lint_report=rep)["passed"]
    freeze(d, lint_report=rep)
    payload = read_freeze(d)
    # 家族來源身份照凍結時的算法給（原始說明的倉庫相對路徑 + 雜湊），升版綁定會核對它沒變。
    from fx.screen.v2_lineage import default_family_id
    from fx.stratgen.freeze import file_sha256
    assert default_family_id(d.name) == "alpha"
    idea = d / "來源" / "01-原始說明.md"
    family_source = {"references": [{"uri": f"original-idea:{idea.relative_to(root).as_posix()}",
                                     "sha256": file_sha256(idea)}],
                     "source_type": "generated_original_idea", "family_id": "alpha"}
    payload["current"]["screen_v2"] = {"family_id": "alpha", "classification": "A",
                                       "family_source_evidence": family_source, "source_evidence": A_EVIDENCE}
    payload["history"][-1] = payload["current"]
    (d / "凍結.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (root / "src").symlink_to(config.ROOT / "src")
    git(root.parent, "init", str(root))
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "T")
    git(root, "add", "-A")
    git(root, "commit", "-m", "frozen v1 (A)")
    monkeypatch.setattr(config, "ROOT", root)
    return root, d, payload["current"], family_source


def _a1_record(d, current):
    record = {"code": d.name, "version": 1, "sheet_sha256": current["sheet_sha256"],
              "code_sha256": current["code_sha256"], "ruleset_id": "two_round_v2",
              "lineage": {"classification": "A"}, "ranges": {"tune": ["2015-01-01", "2021-01-01"], "validate": ["2021-01-01", "2024-01-01"]},
              "gates": {"A1": {"status": "fail"}}, "passed": False}
    (d / "篩選記錄.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def _reviewed_v1(d, current, **changes):
    from fx.genflow import state
    from fx.stratgen.freeze import read_verify

    _a1_record(d, current)
    verify = read_verify(d)
    review = {"verdicts": [{"verdict": "符合"}], "verification_sizing": verify["verification_sizing"]}
    old = {"code": d.name, "symbol": "EURUSD", "state": "freezable", "last_step": "freeze",
           "auto_freeze": True, "ruling_mode": "ai", "verify": verify, "review": review,
           "state_note": "已經凍結，無須重複凍結", "auto_retries": 2,
           "steps": [{"n": 1, "step": "tunable", "started": current["frozen_at"],
                      "finished": current["frozen_at"], "message": "預設值下成交不同"},
                     {"n": 2, "step": "freeze", "message": "不能重複凍結"}]}
    state.write(d, {**old, **changes})
    return state.read(d)


def _idle_generation(d):
    from fx.genflow.flow import Flow, GenConfig
    return Flow(d.parent, cfg=GenConfig(log_dir=str(d.parent.parent / "logs")), start_workers=False, git=False)


def test_restart_reconciles_only_verified_existing_freeze_without_retrying_conversion(a_repo):
    from fx.genflow import state
    from fx.web.projection_pages import generation_task_rows

    _, d, current, _ = a_repo
    old = _reviewed_v1(d, current)
    protected = {n: (d / n).read_bytes() for n in ("凍結.json", "校驗記錄.json", "規則單.md", "strategy.py", "篩選記錄.json")}
    flow = _idle_generation(d)
    restored = state.read(d)
    assert restored["state"] == "frozen" and restored["last_step"] is None
    assert restored["steps"] == old["steps"] and restored["auto_freeze"] is True
    assert restored["tunable_blocked"]["code_sha256"] == current["code_sha256"]
    assert restored["tunable_blocked"]["reason"] == "預設值下成交不同"
    assert not flow._tunable_due(d, restored) and not flow.ai_scan()
    for row in (flow.detail(d.name), flow.list()["tasks"][0]):
        assert row["state"] == "frozen" and "已凍結 v1" in row["state_note"]
        assert not row["actions"]["freeze"] and not row["actions"]["rerun"]
    assert flow.status_snapshot()["tasks"][0]["state"] == "frozen"
    assert generation_task_rows(d.parent, flow)[0]["state"] == "frozen"
    before = (d / state.STATE_NAME).read_bytes()
    flow.recover()
    assert flow.request_freeze(d.name) == {"ok": True, "already_frozen": True, "version": 1}
    assert not flow.is_active(d.name) and (d / state.STATE_NAME).read_bytes() == before
    assert {n: (d / n).read_bytes() for n in protected} == protected


@pytest.mark.parametrize("trigger", ["manual", "auto", "review"])
def test_existing_freeze_is_not_enqueued_or_rewritten(a_repo, trigger, monkeypatch):
    from fx.genflow import state
    _, d, current, _ = a_repo
    flow = _idle_generation(d)
    old = _reviewed_v1(d, current, auto_freeze=trigger == "auto")
    before = (d / "凍結.json").read_bytes()
    monkeypatch.setattr(flow.tools, "freeze", lambda *_: pytest.fail("不可重複凍結"))
    if trigger == "manual":
        assert not flow.detail(d.name)["actions"]["freeze"]
        assert flow.request_freeze(d.name)["already_frozen"]
    elif trigger == "auto":
        state.update(d, state="running", running_step="freeze")
        assert flow._step_freeze(d) is None
    else:
        state.update(d, state="running", running_step="review", review=None)
        rec, _ = flow._new_step(d, "review")
        assert flow._after_review(d, rec, old["review"], "抽查通過") is None
    assert state.read(d)["state"] == "frozen" and not flow.is_active(d.name)
    assert (d / "凍結.json").read_bytes() == before


@pytest.mark.parametrize("case", ["eliminated", "bad_review", "failed_verify", "changed_code", "damaged", "trades"])
def test_recovery_does_not_override_failed_checks_or_changed_artifacts(a_repo, case):
    from fx.genflow import state
    from fx.genflow.flow import FlowError
    _, d, current, _ = a_repo
    _reviewed_v1(d, current)
    if case == "eliminated":
        state.update(d, state="eliminated")
    elif case == "bad_review":
        state.update(d, review={"verdicts": [{"verdict": "不符合"}]})
    elif case == "changed_code":
        with (d / "strategy.py").open("a") as out:
            out.write("\n# edited\n")
    elif case == "damaged":
        (d / "凍結.json").write_text("{", encoding="utf-8")
    else:
        path = d / "校驗記錄.json"
        receipt = json.loads(path.read_bytes())
        receipt.update({"passed": False} if case == "failed_verify" else {"trades_sha256": H2})
        path.write_text(json.dumps(receipt), encoding="utf-8")
    before = (d / state.STATE_NAME).read_bytes()
    flow = _idle_generation(d)
    detail = flow.detail(d.name)
    assert detail["state"] != "frozen" and not detail["actions"]["freeze"]
    assert detail["state_label"] != "可凍結"
    with pytest.raises(FlowError):
        flow.request_freeze(d.name)
    assert (d / state.STATE_NAME).read_bytes() == before and not flow.is_active(d.name)


def test_convert_registered_class_a_keeps_trades_and_unblocks_tuning(a_repo, tmp_path):
    from fx.screen.v2_upgrade import declare_upgrade, upgrade_block_reason
    from fx.screen.v2_rules import snapshot_for_submission
    from fx.genflow import state as gen_state
    root, d, current, family_source = a_repo
    assert candidate_reason(d) == "A"
    ledger_path = Path(config.settings()["screen_v2"]["family_ledger"])
    if not ledger_path.is_absolute():
        ledger_path = config.ROOT / ledger_path
    db = LineageLedger(ledger_path)
    fp = {"sheet_sha256": current["sheet_sha256"], "code_sha256": current["code_sha256"]}
    db.register_family("EURUSD", "alpha", "A", family_source, version_evidence=A_EVIDENCE,
                       strategy_code=d.name, version_id=f"{d.name}:v1", freeze_fingerprints=fp)
    db.reserve_first_round("EURUSD", "alpha", f"{d.name}:v1", "req", fp, snapshot_for_submission())
    _a1_record(d, current)
    git(root, "add", "-A")
    git(root, "commit", "-m", "A1 record")
    # 舊規則下：A1 不合格 + 九年評估看過驗證段 ⟹ 不得升版。
    assert "不得" in upgrade_block_reason(db.get_family("EURUSD", "alpha"), "EURUSD", strategies_dir=d.parent,
                                          ledger=db, validation_log=tmp_path / "v.log")
    gen_state.write(d, {"state": "running", "ruling_mode": "ai", "review": {"verdicts": [{"verdict": "符合"}]},
                        "verify": {}, "origin": {}})
    defaults_before = re.search(r"^DEFAULTS = .*$", (d / "strategy.py").read_text(encoding="utf-8"), re.M).group(0)
    rules_before = (d / "規則單.md").read_text(encoding="utf-8").split("## 參數表")[0]

    summary = convert(d, {"fast": "5–15", "atr_mult": "1.0–3.0"}, notes={"fast": "快線常見範圍"},
                      verify_fn=synth_verify, backup_root=tmp_path / "bk", progress=lambda *_: None,
                      record_fn=lambda info: gen_state.update(d, tunable_migration=info))
    assert summary["to_version"] == 2 and summary["classification"] == "B" and summary["validation_seen"] is True
    new = read_freeze(d)["current"]
    assert new["version"] == 2 and new["trades_sha256"] == current["trades_sha256"]
    assert new["screen_v2"]["classification"] == "B"
    assert new["screen_v2"]["source_evidence"]["a_to_b_migration"]["validation_seen"] is True
    src = (d / "strategy.py").read_text(encoding="utf-8")
    assert defaults_before in src and "'fast': (5, 15)" in src and "'atr_mult': (1.0, 3.0)" in src
    sheet_text = (d / "規則單.md").read_text(encoding="utf-8")
    assert "| fast | 10 | 5–15 |" in sheet_text and "| slow | 30 | 固定 |" in sheet_text
    assert sheet_text.split("## 參數表")[0].replace("| 版本 | 2 |", "| 版本 | 1 |") == rules_before
    assert "轉調參升版 v1→v2" in sheet_text and not errs(lint(d))
    family = db.get_family("EURUSD", "alpha")
    assert family["classification"] == "B" and family["upgrades"] == 0
    assert [v["version_id"] for v in family["versions"]] == [f"{d.name}:v1", f"{d.name}:v2"]
    assert db.validation_exposure("EURUSD", "alpha")["validation_seen_in_a1_nine_year"] is True
    doc = f"strategies/{d.name}/screen_v2_upgrade_{d.name}_v2.json"
    assert doc in git(root, "log", "--name-only", "--format=")
    assert declared_migration(d, 2)["ranges"] == {"atr_mult": "1.0–3.0", "fast": "5–15"}
    # 封存後的 A1 不合格不再擋調參升版；升版次數照常計。
    git(root, "add", "-A")
    git(root, "commit", "-m", "v2")
    assert upgrade_block_reason(db.get_family("EURUSD", "alpha"), "EURUSD", strategies_dir=d.parent,
                                ledger=db, validation_log=tmp_path / "v.log") is None
    declare_upgrade(d, symbol="EURUSD", rationale="調參段高原中心", tested_variant="fast=12",
                    ledger_path=ledger_path, change_category="rule_parameter_adjustment",
                    validation_log=tmp_path / "v.log")
    assert db.get_family("EURUSD", "alpha")["upgrades"] == 1
    assert candidate_reason(d) is None


def test_convert_restores_original_when_trades_change(a_repo, tmp_path):
    root, d, current, _ = a_repo
    before = {n: (d / n).read_bytes() for n in ("規則單.md", "strategy.py", "凍結.json")}

    def changed(code_dir, *a):
        rec = synth_verify(code_dir, lint_report=lint(code_dir))
        return {**rec, "trades_sha256": "f" * 64}
    with pytest.raises(TunableRefused, match="逐筆|不同"):
        convert(d, {"fast": "5–15"}, verify_fn=changed, backup_root=tmp_path / "bk", progress=lambda *_: None)
    assert {n: (d / n).read_bytes() for n in before} == before
    assert freeze_status(d)["version"] == 1 and candidate_reason(d) == "A"


def test_convert_calls_implement_hook_and_refuses_defaults_change(a_repo, tmp_path):
    """舊實現要由寫實現的代理改參數處理：鉤子收到範圍；動到 DEFAULTS 就整個還原。"""
    root, d, current, _ = a_repo
    before = {n: (d / n).read_bytes() for n in ("規則單.md", "strategy.py", "凍結.json")}
    seen = []

    def bad_impl(code_dir, ranges):
        seen.append(ranges)
        src = (code_dir / "strategy.py").read_text(encoding="utf-8")
        (code_dir / "strategy.py").write_text(src.replace('"fast": 10,', '"fast": 11,', 1), encoding="utf-8")
    with pytest.raises(TunableRefused, match="DEFAULTS"):
        convert(d, {"fast": "5–15"}, verify_fn=synth_verify, backup_root=tmp_path / "bk",
                progress=lambda *_: None, implement_fn=bad_impl)
    assert seen == [{"fast": "5–15"}]
    assert {n: (d / n).read_bytes() for n in before} == before and candidate_reason(d) == "A"


# ── 生成流程：AI 模式自動排入「轉調參」，失敗不淘汰原版 ──
def _flow(tmp_path):
    from fx.genflow.flow import Flow, GenConfig
    return Flow(tmp_path / "strategies", cfg=GenConfig(ai_autopilot=False), tools=object())


def test_ai_decide_enqueues_conversion_and_parks_after_budget(tmp_path, monkeypatch):
    from fx.genflow import flow as flow_module
    from fx.stratgen import tunable
    f = _flow(tmp_path)
    f.cfg.ai_tunable_migration = True
    d = tmp_path / "strategies" / "a_i01"
    _write_freeze(d, "A")
    monkeypatch.setattr(tunable, "candidate_reason", lambda _d: "A")
    st = {"state": "frozen", "ruling_mode": "ai", "auto_retries": 2}
    kind, step, fields, note = f._ai_decide(d, st)
    assert (kind, step) == ("enqueue", "tunable") and fields["auto_retries"] == 0 and "可調參數" in note
    assert f._ai_decide(d, st, may_enqueue=False) is None
    failed = {"state": "tunable_failed", "ruling_mode": "ai", "auto_retries": flow_module.FAIL_RETRY_MAX,
              "last_step": "tunable", "state_note": "成交不同"}
    kind, step, fields, _ = f._ai_decide(d, failed)
    assert kind == "wait" and fields["state"] == "frozen" and fields["tunable_blocked"]["version"] == 1
    parked = {**failed, **fields}
    assert not f._tunable_due(d, parked)
    f.cfg.ai_tunable_migration = False
    assert f._ai_decide(d, st) is None


def test_impl_failed_on_missing_ranges_goes_back_to_sheet(tmp_path):
    f = _flow(tmp_path)
    d = tmp_path / "strategies" / "x_i01"
    d.mkdir(parents=True)
    st = {"state": "impl_failed", "ruling_mode": "ai", "auto_retries": 0, "last_step": "impl",
          "lint": {"ok": False, "errors": [f"規則單第 60 行：{NO_TUNABLE_MSG}"]}}
    f.cfg.ai_retry_backoff_s = []
    kind, step, _, _ = f._ai_decide(d, st, now=datetime.now(timezone.utc))
    assert (kind, step) == ("enqueue", "sheet")


def test_next_step_and_labels_for_conversion():
    from fx.genflow import state as stt
    from fx.genflow.flow import Flow
    assert Flow.next_step({"state": "tunable_failed"}) == "tunable"
    assert stt.STEPS["tunable"] == "轉調參" and stt.label({"state": "tunable_failed"}) == "轉調參未通過"
    assert stt.label({"state": "running", "running_step": "tunable"}) == "轉調參中"


@pytest.mark.parametrize("impl_status", ["done", "blocked_but_edited", "blocked_untouched"])
def test_flow_tunable_step_runs_both_agents_and_converts(a_repo, tmp_path, monkeypatch, impl_status):
    """生成流程的「轉調參」步驟：規則單代理給範圍 → 寫實現代理只改參數處理 → 預設值成交相同 → 升版凍結為 B。
    代理交回了改過的 strategy.py 卻報 blocked（12-08 實跑見過「校驗待平台執行」）時照樣交平台核對；沒改才算受阻。"""
    from fx.genflow import claude as cl
    from fx.genflow import state as gen_state
    from fx.genflow.flow import Flow, GenConfig
    from fx.stratgen.freeze import read_verify
    root, d, current, _ = a_repo
    gen_state.write(d, {"state": "frozen", "ruling_mode": "ai", "review": {"verdicts": [{"verdict": "符合"}]},
                        "verify": {}, "origin": {}})

    class Tools:
        def verify(self, code_dir, start, end):
            synth_verify(code_dir, lint_report=lint(code_dir))
            return {"outcome": "completed"}

    f = Flow(root / "strategies", cfg=GenConfig(ai_autopilot=False, os_sandbox=False), tools=Tools(),
             log_root=tmp_path / "logs", ws_root=tmp_path / "ws")
    calls = []

    def fake_call(dd, role, step, task, base, ws, log_dir, allow, prof, **_):
        calls.append((role, step, list(allow)))
        body = ({"status": "done", "ranges": {"fast": "5–15", "rr": "1.0–3.0"}, "notes": {"fast": "常見範圍"}}
                if role == "sheet" else
                {"status": "done"} if impl_status == "done" else {"status": "blocked", "issues": ["校驗待平台執行"]})
        if role == "impl":
            # 寫實現的代理看得到平台已補好的範圍，不動 DEFAULTS。
            target = ws / "strategies" / dd.name / "strategy.py"
            assert "'fast': (5, 15)" in target.read_text(encoding="utf-8")
            if impl_status == "blocked_but_edited":
                target.write_text(target.read_text(encoding="utf-8") + "\n# 參數處理已改\n", encoding="utf-8")
        return cl.RunResult(rc=0, outcome="ok", result_text=f"好了\n```結論JSON\n{json.dumps(body)}\n```\n")
    monkeypatch.setattr(f, "_call", fake_call)
    monkeypatch.setattr(f, "_copy_safe_sources", lambda *a, **k: (set(), []))
    f._step_tunable(d)
    st = gen_state.read(d)
    assert [c[:2] for c in calls] == [("sheet", "tunable"), ("impl", "tunable")]
    if impl_status == "blocked_untouched":
        assert st["state"] == "tunable_failed" and "無法只改參數處理" in st["state_note"]
        assert read_freeze(d)["current"]["version"] == 1 and candidate_reason(d) == "A"
        return
    assert calls[0][2] == [] and f"Edit(strategies/{d.name}/strategy.py)" in calls[1][2]
    assert st["state"] == "frozen" and st["tunable_converted"]["to_version"] == 2, st.get("state_note")
    new = read_freeze(d)["current"]
    assert new["version"] == 2 and new["screen_v2"]["classification"] == "B"
    assert new["trades_sha256"] == current["trades_sha256"] == read_verify(d)["trades_sha256"]
    assert candidate_reason(d) is None


def test_convert_int_written_default_with_fractional_range(a_repo_int_rr, tmp_path):
    """預設值寫成整數 2、AI 給 1.5–3.0：按小數參數處理，規則單與 DEFAULTS 的寫法一起改成 2.0，成交不變（12-08 實跑 22 份卡在這裡）。"""
    from fx.stratgen.retune import read_defaults
    root, d, current, _ = a_repo_int_rr
    assert read_defaults((d / "strategy.py").read_text(encoding="utf-8"))["rr"] == 2
    summary = convert(d, {"rr": "1.5–3.0"}, verify_fn=synth_verify, backup_root=tmp_path / "bk",
                      progress=lambda *_: None)
    assert summary["to_version"] == 2
    src = (d / "strategy.py").read_text(encoding="utf-8")
    rr = read_defaults(src)["rr"]
    assert rr == 2.0 and isinstance(rr, float)
    assert "| rr | 2.0 | 1.5–3.0 |" in (d / "規則單.md").read_text(encoding="utf-8")
    assert not [i for i in lint(d).issues if i.level == "error"]
    assert read_freeze(d)["current"]["trades_sha256"] == current["trades_sha256"]


def test_rerun_reuses_committed_declaration_even_if_judgement_changed(a_repo, tmp_path, monkeypatch):
    """首跑已提交申報（當時判定口徑較舊），重跑時現行判定不同：沿用已提交的申報，不再撞「理由不可覆寫」（12-08 實跑 3hcrddqrnq4）。"""
    import fx.stratgen.tunable as tun
    root, d, current, family_source = a_repo
    ledger_path = Path(config.settings()["screen_v2"]["family_ledger"])
    if not ledger_path.is_absolute():
        ledger_path = config.ROOT / ledger_path
    db = LineageLedger(ledger_path)
    fp = {"sheet_sha256": current["sheet_sha256"], "code_sha256": current["code_sha256"]}
    db.register_family("EURUSD", "alpha", "A", family_source, version_evidence=A_EVIDENCE,
                       strategy_code=d.name, version_id=f"{d.name}:v1", freeze_fingerprints=fp)
    _a1_record(d, current)
    git(root, "add", "-A")
    git(root, "commit", "-m", "A1 record")

    real_seen = tun._validation_seen
    monkeypatch.setattr(tun, "_validation_seen", lambda *a: {**real_seen(*a), "validation_seen": False})  # 舊口徑

    def changed(code_dir, *a):
        rec = synth_verify(code_dir, lint_report=lint(code_dir))
        return {**rec, "trades_sha256": "f" * 64}
    with pytest.raises(TunableRefused):
        convert(d, {"fast": "5–15"}, verify_fn=changed, backup_root=tmp_path / "bk", progress=lambda *_: None)
    assert declared_migration(d, 2)["validation_seen"] is False

    monkeypatch.setattr(tun, "_validation_seen", real_seen)              # 現行口徑判為已看過
    summary = convert(d, {"fast": "4–16"}, verify_fn=synth_verify, backup_root=tmp_path / "bk2", progress=lambda *_: None)
    assert summary["to_version"] == 2 and summary["validation_seen"] is True
    assert "已看過驗證段" in (d / "規則單.md").read_text(encoding="utf-8")
    assert declared_migration(d, 2)["ranges"] == {"fast": "5–15"}      # 沿用首跑申報的範圍
