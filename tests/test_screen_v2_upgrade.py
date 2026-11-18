from __future__ import annotations

import json
import hashlib
import subprocess
from pathlib import Path

import pytest

from fx.screen.v2_lineage import LineageError, LineageLedger
from fx.screen.v2_upgrade import bind_frozen_version, declare_upgrade
from fx.stratgen.sheet import sheet_sha256

H1, H2 = "1" * 64, "2" * 64
FAMILY_SOURCE = {"references": [{"uri": "original-idea:alpha", "sha256": H1}],
                 "source_type": "generated_original_idea", "family_id": "alpha"}
EVIDENCE = {"tunable_parameters": True,
            "references": [{"uri": "rule-sheet:alpha", "sha256": H2}]}


def _register(path, sheet_hash, code_hash):
    ledger = LineageLedger(path)
    ledger.register_family("EURUSD", "alpha", "B", FAMILY_SOURCE, version_evidence=EVIDENCE,
                           strategy_code="alpha_i01", version_id="alpha_i01:v1",
                           freeze_fingerprints={"sheet_sha256": sheet_hash, "code_sha256": code_hash})
    return ledger


def _old_freeze(path):
    path.mkdir(parents=True)
    (path / "規則單.md").write_text("sheet", encoding="utf-8")
    (path / "strategy.py").write_text("strategy", encoding="utf-8")
    sheet_hash = sheet_sha256(path / "規則單.md")
    code_hash = hashlib.sha256((path / "strategy.py").read_bytes()).hexdigest()
    current = {"version": 1, "date": "2026-01-01", "frozen_at": "2026-01-01T00:00:00.000000+00:00",
               "sheet_sha256": sheet_hash, "code_sha256": code_hash,
               "screen_v2": {"family_id": "alpha", "classification": "B",
                             "family_source_evidence": FAMILY_SOURCE, "source_evidence": EVIDENCE}}
    (path / "凍結.json").write_text(json.dumps({"current": current, "history": [current]}), encoding="utf-8")
    return sheet_hash, code_hash


def _git_init(root):
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "codex@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Codex Test"], check=True)


def _git_commit(root, *paths):
    subprocess.run(["git", "-C", str(root), "add", *paths], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "test audit checkpoint"],
                   check=True, capture_output=True)


def test_declare_before_cross_generation_freeze_binds_real_hashes(tmp_path, monkeypatch):
    ledger_path = tmp_path / "family.sqlite3"
    from fx.data import config as data_config
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    old = tmp_path / "strategies" / "alpha_i01"
    sheet_hash, code_hash = _old_freeze(old)
    _git_init(tmp_path)
    _git_commit(tmp_path, "strategies/alpha_i01")
    db = _register(ledger_path, sheet_hash, code_hash)
    intent = declare_upgrade(old, symbol="EURUSD", rationale="修正下單單位轉換錯誤",
                             tested_variant="同策略邏輯，修正point換算", ledger_path=ledger_path,
                             version_id="alpha_i02:v1")
    _git_commit(tmp_path, "strategies/alpha_i01/screen_v2_upgrade_alpha_i02_v1.json")
    assert intent["bound"] == 0

    new = tmp_path / "strategies" / "alpha_i02"
    new.mkdir()
    record = {"version": 1, "frozen_at": "2026-12-01T00:00:00.000000+00:00",
              "sheet_sha256": "3" * 64, "code_sha256": "4" * 64,
              "screen_v2": {"family_id": "alpha", "classification": "B",
                            "family_source_evidence": FAMILY_SOURCE,
                            "source_evidence": {"tunable_parameters": True,
                                "references": [{"uri": "strategy:alpha_i02", "sha256": "4" * 64}]}}}
    bound = bind_frozen_version(new, "EURUSD", record, ledger_path=ledger_path)
    version = next(item for item in bound["versions"] if item["version_id"] == "alpha_i02:v1")
    assert version["strategy_code"] == "alpha_i02"
    assert version["upgrade_reason"] == "修正下單單位轉換錯誤"
    assert version["freeze_fingerprints"] == {"code_sha256": "4" * 64, "sheet_sha256": "3" * 64}


def test_v2_freeze_without_prior_intent_is_refused(tmp_path):
    ledger_path = tmp_path / "family.sqlite3"
    target = tmp_path / "strategies" / "alpha_i02"
    target.mkdir(parents=True)
    sheet_hash, code_hash = "a" * 64, "b" * 64
    db = _register(ledger_path, sheet_hash, code_hash)
    record = {"version": 1, "frozen_at": "2026-01-02T00:00:00+00:00",
              "sheet_sha256": "3" * 64, "code_sha256": "4" * 64,
              "screen_v2": {"family_id": "alpha", "classification": "B",
                            "family_source_evidence": FAMILY_SOURCE, "source_evidence": EVIDENCE}}
    with pytest.raises(LineageError, match="編輯前申報"):
        bind_frozen_version(target, "EURUSD", record, ledger_path=ledger_path)


def test_holdout_between_declaration_and_bind_blocks_family_upgrade(tmp_path, monkeypatch):
    from fx.data import config as data_config
    from fx.screen.v2_lineage import canonical_hash
    from fx.screen.v2_rules import RulesSnapshot, canonical_json, load_rules, snapshot_for_submission

    ledger_path = tmp_path / "family.sqlite3"
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    old = tmp_path / "strategies" / "alpha_i01"
    sheet_hash, code_hash = _old_freeze(old)
    _git_init(tmp_path)
    _git_commit(tmp_path, "strategies/alpha_i01")
    db = _register(ledger_path, sheet_hash, code_hash)
    db.reserve_first_round("EURUSD", "alpha", "alpha_i01:v1", "screen", {"sheet_sha256": sheet_hash,
                            "code_sha256": code_hash}, snapshot_for_submission())
    declare_upgrade(old, symbol="EURUSD", rationale="修正實現偏差", tested_variant="固定參數實現修正",
                    ledger_path=ledger_path, version_id="alpha_i01:v2")
    _git_commit(tmp_path, "strategies/alpha_i01/screen_v2_upgrade_alpha_i01_v2.json")
    cfg = load_rules().config
    snap = RulesSnapshot("two_round_v2", True, canonical_hash(cfg), canonical_json(cfg), "v2")
    start = cfg["intervals"]["holdout"]["start"]
    db.reserve_holdout("EURUSD", "alpha", "alpha_i01:v1", "holdout", start,
                       "2026-11-19T00:00:00Z", snap.as_dict())
    record = {"version": 2, "frozen_at": "2026-12-01T00:00:00+00:00",
              "sheet_sha256": "3" * 64, "code_sha256": "4" * 64,
              "screen_v2": {"family_id": "alpha", "classification": "B",
                            "family_source_evidence": FAMILY_SOURCE, "source_evidence": EVIDENCE}}
    with pytest.raises(LineageError, match="holdout"):
        bind_frozen_version(old, "EURUSD", record, ledger_path=ledger_path)


def test_normal_freeze_auto_binds_declared_upgrade(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fx.data import config as data_config
    from fx.stratgen import freeze as freeze_module
    from fx.stratgen.sheet import file_sha256, normalized_text, sheet_sha256

    ledger_path = tmp_path / "family.sqlite3"
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    old = tmp_path / "strategies" / "alpha_i01"
    old_sheet, old_code = _old_freeze(old)
    _git_init(tmp_path)
    _git_commit(tmp_path, "strategies/alpha_i01")
    _register(ledger_path, old_sheet, old_code)
    declare_upgrade(old, symbol="EURUSD", rationale="修正下單單位轉換錯誤",
                    tested_variant="相同規則參數下修正單位換算", ledger_path=ledger_path,
                    version_id="alpha_i01:v2")
    _git_commit(tmp_path, "strategies/alpha_i01/screen_v2_upgrade_alpha_i01_v2.json")
    sheet_path, code_path = old / "規則單.md", old / "strategy.py"
    sheet_path.write_text("# updated sheet\n", encoding="utf-8")
    code_path.write_text("# updated strategy\n", encoding="utf-8")
    new_sheet, new_code = sheet_sha256(sheet_path), file_sha256(code_path)
    source = {"tunable_parameters": True,
              "references": [{"uri": "rule-sheet:alpha-v2", "sha256": new_sheet},
                             {"uri": "strategy:alpha-v2", "sha256": new_code}]}
    v2_meta = {"family_id": "alpha", "classification": "B",
               "family_source_evidence": FAMILY_SOURCE, "source_evidence": source}
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"family_ledger": str(ledger_path)}})
    monkeypatch.setattr(freeze_module, "freeze_eligibility", lambda *a, **k: {"eligible": True, "reasons": []})
    monkeypatch.setattr(freeze_module, "read_verify", lambda _: {"passed": True, "time": "now"})
    monkeypatch.setattr(freeze_module, "_build_v2_provenance", lambda *a: v2_meta)
    monkeypatch.setattr(freeze_module, "parse", lambda _: SimpleNamespace(rules=[], questions=[], rulings=[]))
    monkeypatch.setattr(freeze_module, "set_status_and_freeze_log", lambda original, *args: original)
    monkeypatch.setattr(freeze_module, "normalized_text", normalized_text)
    report = SimpleNamespace(version=2, sheet_sha256=new_sheet, code_sha256=new_code,
                             errors=[], open_questions=[])
    rec = freeze_module.freeze(old, lint_report=report)
    assert rec["version"] == 2
    version = next(v for v in LineageLedger(ledger_path).get_family("EURUSD", "alpha")["versions"]
                   if v["version_id"] == "alpha_i01:v2")
    assert version["freeze_fingerprints"] == {"sheet_sha256": new_sheet, "code_sha256": new_code}
    assert version["upgrade_reason"] == "修正下單單位轉換錯誤"
