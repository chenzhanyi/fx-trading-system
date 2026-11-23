from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fx.data import config as data_config
from fx.genflow import state as gen_state
from fx.genflow.flow import Flow
from fx.stratgen.freeze import _build_v2_provenance


def _files(path, code="alpha_i01"):
    path.mkdir(parents=True)
    (path / "規則單.md").write_text("# sheet", encoding="utf-8")
    (path / "strategy.py").write_text("# strategy", encoding="utf-8")
    source = path / gen_state.SOURCE_DIR
    source.mkdir()
    (source / gen_state.ORIGINAL_NAME).write_text("# Original fixed idea", encoding="utf-8")


def _sheet(params=()):
    return SimpleNamespace(params=list(params))


def _param(name, default="3", allowed="固定"):
    return SimpleNamespace(name=name, default_raw=default, range_raw=allowed)


def _step(name, number):
    return {"n": number, "step": name, "finished": f"2026-01-01T00:00:0{number}Z", "outcome": "ok"}


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_freeze_derives_a_from_complete_controlled_generation_not_empty_claim(tmp_path, monkeypatch):
    code_dir = tmp_path / "alpha_i01"
    _files(code_dir)
    st = {"state": "freezable", "steps": [_step(name, i) for i, name in enumerate(
        ("sheet", "sheet", "impl", "impl", "impl", "review"), start=1)],
        "verify": {"passed": True}, "review": {"verdicts": [{"verdict": "符合"}]},
        "origin": {"family_id": "alpha"}}
    (code_dir / gen_state.STATE_NAME).write_text(json.dumps(st), encoding="utf-8")
    (code_dir / "校驗記錄.json").write_text(json.dumps({"passed": True,
        "sheet_sha256": _sha(code_dir / "規則單.md"), "code_sha256": _sha(code_dir / "strategy.py")}), encoding="utf-8")
    monkeypatch.setattr(data_config, "path", lambda key: tmp_path / "runs")
    provenance = _build_v2_provenance(code_dir, _sheet([_param("fast")]), _sha(code_dir / "規則單.md"), _sha(code_dir / "strategy.py"))
    assert provenance["classification"] == "A"
    assert provenance["family_id"] == "alpha"
    evidence = provenance["source_evidence"]
    assert evidence["fixed_parameters"] is True
    assert evidence["no_result_driven_edits"] is True
    assert evidence["workflow_audit"]["complete_successful_pipeline"] is True
    assert all(len(ref["sha256"]) == 64 for ref in evidence["references"])
    assert provenance["family_source_evidence"]["references"][0]["uri"].startswith("original-idea:")


def test_freeze_derives_b_from_tunable_ranges_and_keeps_family_source_separate(tmp_path, monkeypatch):
    code_dir = tmp_path / "alpha_i02"
    _files(code_dir)
    monkeypatch.setattr(data_config, "path", lambda key: tmp_path / "runs")
    provenance = _build_v2_provenance(code_dir, _sheet([_param("fast", allowed="2–8")]), _sha(code_dir / "規則單.md"), _sha(code_dir / "strategy.py"))
    assert provenance["classification"] == "B"
    assert provenance["source_evidence"]["tunable_parameters"] is True
    assert provenance["source_evidence"]["tunable_parameter_names"] == ["fast"]
    assert provenance["family_source_evidence"]["references"][0]["uri"].startswith("original-idea:")


def test_freeze_does_not_infer_a_from_missing_history_and_accepts_impl_retries(tmp_path, monkeypatch):
    code_dir = tmp_path / "alpha_i01"
    _files(code_dir)
    monkeypatch.setattr(data_config, "path", lambda key: tmp_path / "runs")
    assert _build_v2_provenance(code_dir, _sheet([_param("fast")]), _sha(code_dir / "規則單.md"), _sha(code_dir / "strategy.py")) is None
    st = {"steps": [_step(name, i) for i, name in enumerate(
        ("sheet", "impl", "verify", "impl", "verify", "review"), start=1)],
        "verify": {"passed": True}, "review": {"verdicts": [{"verdict": "符合"}]}}
    (code_dir / gen_state.STATE_NAME).write_text(json.dumps(st), encoding="utf-8")
    (code_dir / "校驗記錄.json").write_text(json.dumps({"passed": True,
        "sheet_sha256": _sha(code_dir / "規則單.md"), "code_sha256": _sha(code_dir / "strategy.py")}), encoding="utf-8")
    provenance = _build_v2_provenance(code_dir, _sheet([_param("fast")]), _sha(code_dir / "規則單.md"), _sha(code_dir / "strategy.py"))
    assert provenance["classification"] == "A"  # Implementation retries are compatible with fixed rules.


def test_genflow_finish_step_persists_artifact_hashes(tmp_path):
    code_dir = tmp_path / "alpha_i01"
    _files(code_dir)
    (code_dir / "校驗記錄.json").write_text('{"passed": true}', encoding="utf-8")
    gen_state.write(code_dir, {"code": code_dir.name, "state": "running", "steps": []})
    flow = Flow(tmp_path, tools=object(), start_workers=False, git=False)
    event = {"n": 1, "step": "impl", "started": datetime.now(timezone.utc).isoformat(),
             "finished": None, "outcome": "ok", "message": "done"}
    flow._finish_step(code_dir, event, state="running", note="實現完成",
                      verify={"passed": True, "checks": []})
    stored = gen_state.read(code_dir)["steps"][0]["artifact_fingerprints"]
    assert stored["sheet_sha256"] == _sha(code_dir / "規則單.md")
    assert stored["code_sha256"] == _sha(code_dir / "strategy.py")
    assert len(stored["params_sha256"]) == 64
    assert len(stored["verify_record_sha256"]) == 64
    assert len(stored["result_sha256"]) == 64


def test_registered_v2_member_cannot_freeze_when_new_provenance_is_missing(tmp_path, monkeypatch):
    from fx.data import config as data_config
    from fx.screen.v2_lineage import LineageLedger
    from fx.stratgen import freeze as freeze_module

    code_dir = tmp_path / "strategies" / "alpha_i01"
    _files(code_dir)
    sheet_hash, code_hash = _sha(code_dir / "規則單.md"), _sha(code_dir / "strategy.py")
    family_source = {"references": [{"uri": "original-idea:alpha", "sha256": "1" * 64}]}
    evidence = {"tunable_parameters": True,
                "references": [{"uri": "strategy:alpha", "sha256": "2" * 64}]}
    current = {"version": 1, "date": "2026-01-01", "frozen_at": "2026-01-01T00:00:00+00:00",
               "sheet_sha256": sheet_hash, "code_sha256": code_hash,
               "screen_v2": {"family_id": "alpha", "classification": "B",
                             "family_source_evidence": family_source, "source_evidence": evidence}}
    (code_dir / "凍結.json").write_text(json.dumps({"current": current, "history": [current]}), encoding="utf-8")
    ledger_path = tmp_path / "lineage.sqlite3"
    LineageLedger(ledger_path).register_family("EURUSD", "alpha", "B", family_source,
        version_evidence=evidence, strategy_code=code_dir.name, version_id="alpha_i01:v1",
        freeze_fingerprints={"sheet_sha256": sheet_hash, "code_sha256": code_hash})
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"family_ledger": str(ledger_path)}})
    monkeypatch.setattr(freeze_module, "freeze_eligibility", lambda *a, **k: {"eligible": True, "reasons": []})
    monkeypatch.setattr(freeze_module, "read_verify", lambda _: {"passed": True, "time": "now"})
    monkeypatch.setattr(freeze_module, "_build_v2_provenance", lambda *a: None)
    monkeypatch.setattr(freeze_module, "parse", lambda _: SimpleNamespace(rules=[], questions=[], rulings=[]))
    report = SimpleNamespace(version=2, sheet_sha256=sheet_hash, code_sha256=code_hash,
                             errors=[], open_questions=[])
    with pytest.raises(freeze_module.FreezeRefused, match="來源分類"):
        freeze_module.freeze(code_dir, lint_report=report)


def test_ai_never_ran_quota_step_is_excluded_but_other_failures_are_not():
    """2026-11-23 裁定：額度用盡且 token 全 0 的失敗步驟不破壞 A 類的一次走完；有輸出或非額度錯誤照舊算失敗。"""
    from fx.stratgen.freeze import _ai_never_ran
    zero = {"input_tokens": 0, "output_tokens": 0}
    quota = {"step": "sheet", "outcome": "error", "finished": "t",
             "message": "AI 運行出錯：You've hit your 5-hour limit · resets 3am (Asia/Singapore)",
             "calls": [{"outcome": "error", "usage": zero}]}
    assert _ai_never_ran(quota)
    assert not _ai_never_ran({**quota, "calls": [{"outcome": "error", "usage": {"input_tokens": 5, "output_tokens": 0}}]})
    assert not _ai_never_ran({**quota, "message": "AI 運行出錯：語法錯誤"})
    assert not _ai_never_ran({**quota, "outcome": "ok"})
    assert not _ai_never_ran({**quota, "finished": None})
