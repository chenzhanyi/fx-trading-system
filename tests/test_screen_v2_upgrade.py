from __future__ import annotations

import json
import hashlib
import subprocess
from datetime import datetime, timedelta, timezone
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
    # 凍結時刻必須晚於上面申報的時刻；用「現在 + 1 天」，不寫死日期（寫死的 2026-12-01 一過就變紅）
    frozen_at = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="microseconds")
    record = {"version": 1, "frozen_at": frozen_at,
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
    # Declared before v1 entered the first round (later declarations are refused outright).
    declare_upgrade(old, symbol="EURUSD", rationale="修正實現偏差", tested_variant="固定參數實現修正",
                    ledger_path=ledger_path, version_id="alpha_i01:v2",
                    validation_log=tmp_path / "validation.log")
    _git_commit(tmp_path, "strategies/alpha_i01/screen_v2_upgrade_alpha_i01_v2.json")
    db.reserve_first_round("EURUSD", "alpha", "alpha_i01:v1", "screen", {"sheet_sha256": sheet_hash,
                            "code_sha256": code_hash}, snapshot_for_submission())
    cfg = load_rules().config
    snap = RulesSnapshot("two_round_v2", True, canonical_hash(cfg), canonical_json(cfg), "v2")
    start = cfg["intervals"]["holdout"]["start"]
    db.reserve_holdout("EURUSD", "alpha", "alpha_i01:v1", "holdout", start,
                       "2026-11-19T00:00:00Z", snap.as_dict())
    record = {"version": 2, "frozen_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
              "sheet_sha256": "3" * 64, "code_sha256": "4" * 64,
              "screen_v2": {"family_id": "alpha", "classification": "B",
                            "family_source_evidence": FAMILY_SOURCE, "source_evidence": EVIDENCE}}
    with pytest.raises(LineageError, match="拒絕升版"):
        bind_frozen_version(old, "EURUSD", record, ledger_path=ledger_path,
                            validation_log=tmp_path / "validation.log")
    # The ledger's own holdout guard still holds independently of the 11-23 rule.
    with pytest.raises(LineageError, match="holdout"):
        db.bind_upgrade("EURUSD", "alpha", "alpha_i01:v2", "alpha_i01",
                        {"sheet_sha256": "3" * 64, "code_sha256": "4" * 64}, EVIDENCE)


def _screen_record(directory, sheet_hash, code_hash, gates, **extra):
    record = {"code": directory.name, "version": 1, "sheet_sha256": sheet_hash, "code_sha256": code_hash,
              "ruleset_id": "two_round_v2", "lineage": {"classification": "B"}, "gates": gates, **extra}
    (directory / "篩選記錄.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def _setup_family(tmp_path, monkeypatch):
    from fx.data import config as data_config
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    old = tmp_path / "strategies" / "alpha_i01"
    sheet_hash, code_hash = _old_freeze(old)
    db = _register(tmp_path / "family.sqlite3", sheet_hash, code_hash)
    return old, sheet_hash, code_hash, db


def _declare(old, tmp_path, log=None):
    return declare_upgrade(old, symbol="EURUSD", rationale="修正", tested_variant="修正後版本",
                           ledger_path=tmp_path / "family.sqlite3", version_id="alpha_i01:v2",
                           validation_log=log or tmp_path / "validation.log")


def test_upgrade_refused_after_first_round_failure(tmp_path, monkeypatch):
    old, sheet_hash, code_hash, db = _setup_family(tmp_path, monkeypatch)
    _screen_record(old, sheet_hash, code_hash, {"1": {"status": "fail"}, "2": {"status": "not_reached"}})
    with pytest.raises(LineageError, match="第一輪不合格"):
        _declare(old, tmp_path)
    assert db.upgrade_intent("EURUSD", "alpha", "alpha_i01:v2") is None
    assert db.get_family("EURUSD", "alpha")["upgrades"] == 0


@pytest.mark.parametrize("gid", ["5", "A5"])
def test_upgrade_refused_after_validation_use_in_record(tmp_path, monkeypatch, gid):
    old, sheet_hash, code_hash, db = _setup_family(tmp_path, monkeypatch)
    _screen_record(old, sheet_hash, code_hash, {gid: {"status": "pass"}},
                   validation_use={"range": ["2021-01-01", "2024-01-01"], "passed": True})
    with pytest.raises(LineageError, match="已動用驗證段"):
        _declare(old, tmp_path)


def test_upgrade_refused_after_validation_log_use_or_pending_marker(tmp_path, monkeypatch):
    from fx.screen import core
    from types import SimpleNamespace
    old, sheet_hash, code_hash, db = _setup_family(tmp_path, monkeypatch)
    log = tmp_path / "validation.log"
    marker = core.validation_pending_path(log, "alpha_i01", sheet_hash, code_hash)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("pending")
    with pytest.raises(LineageError, match="已動用驗證段"):
        _declare(old, tmp_path, log)
    marker.unlink()
    core._append_log(log, SimpleNamespace(code="alpha_i01", version=1, sheet_sha256=sheet_hash,
                                          code_sha256=code_hash, symbol="EURUSD", timeframe="H1"),
                     ["2021-01-01", "2024-01-01"], False)
    with pytest.raises(LineageError, match="已動用驗證段"):
        _declare(old, tmp_path, log)


def test_upgrade_refused_when_reserved_version_has_no_readable_outcome(tmp_path, monkeypatch):
    from fx.screen.v2_rules import snapshot_for_submission
    old, sheet_hash, code_hash, db = _setup_family(tmp_path, monkeypatch)
    db.reserve_first_round("EURUSD", "alpha", "alpha_i01:v1", "screen",
                           {"sheet_sha256": sheet_hash, "code_sha256": code_hash}, snapshot_for_submission())
    with pytest.raises(LineageError, match="結果未明"):
        _declare(old, tmp_path)


def test_revision1_class_a_record_counts_as_validation_use(tmp_path, monkeypatch):
    old, sheet_hash, code_hash, db = _setup_family(tmp_path, monkeypatch)
    _screen_record(old, sheet_hash, code_hash, {"A1": {"status": "pass"}, "A4": {"status": "pass"}},
                   lineage={"classification": "A"}, ranges={"development": ["2015-01-01", "2024-01-01"]})
    with pytest.raises(LineageError, match="已動用驗證段"):
        _declare(old, tmp_path)


def test_tuning_upgrade_before_first_round_is_still_allowed(tmp_path, monkeypatch):
    """B's tuned version consumes one upgrade before the family ever enters the first round."""
    old, sheet_hash, code_hash, db = _setup_family(tmp_path, monkeypatch)
    # A record of an unrelated older fingerprint must not block this version.
    _screen_record(old, "9" * 64, code_hash, {"1": {"status": "fail"}})
    intent = _declare(old, tmp_path)
    assert intent["bound"] == 0
    assert db.get_family("EURUSD", "alpha")["upgrades"] == 1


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


# ── 從未送篩的 v1：升版前按篩選端口徑補登家族（B 類調參流程） ──
def _reservation_rows(ledger_path):
    import sqlite3
    with sqlite3.connect(ledger_path) as db:
        return db.execute("SELECT COUNT(*) FROM first_round_reservations").fetchone()[0]


def test_ensure_family_registers_unscreened_v1_without_reserving_first_round(tmp_path, monkeypatch):
    from fx.screen.v2_upgrade import ensure_family_registered, validate_registered_upgrade
    from fx.screen.v2_rules import snapshot_for_submission

    ledger_path = tmp_path / "family.sqlite3"
    from fx.data import config as data_config
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    old = tmp_path / "strategies" / "alpha_i01"
    sheet_hash, code_hash = _old_freeze(old)
    _git_init(tmp_path)
    _git_commit(tmp_path, "strategies/alpha_i01")

    assert ensure_family_registered(old, "EURUSD", ledger_path=ledger_path) is True
    db = LineageLedger(ledger_path)
    family = db.get_family("EURUSD", "alpha")
    assert family["classification"] == "B" and family["source_evidence"] == FAMILY_SOURCE
    assert family["n"] is None and family["upgrades"] == 0
    assert [(v["version_id"], v["strategy_code"], v["freeze_fingerprints"], v["source_evidence"],
             v["upgrade_reason"]) for v in family["versions"]] == [
        ("alpha_i01:v1", "alpha_i01", {"sheet_sha256": sheet_hash, "code_sha256": code_hash}, EVIDENCE, None)]
    assert db.family_n("EURUSD", "alpha") is None
    assert db.first_round_reservation("EURUSD", "alpha", "alpha_i01:v1") is None
    assert _reservation_rows(ledger_path) == 0
    # Idempotent: second call leaves the family untouched.
    assert ensure_family_registered(old, "EURUSD", ledger_path=ledger_path) is False
    assert db.get_family("EURUSD", "alpha") == family

    # v1 never screened ⟹ neither validation use nor a failed first round ⟹ upgrade allowed.
    intent = declare_upgrade(old, symbol="EURUSD", rationale="調參段選參", tested_variant="只改預設值",
                             ledger_path=ledger_path, change_category="rule_parameter_adjustment",
                             validation_log=tmp_path / "validation.log")
    assert intent["version_id"] == "alpha_i01:v2" and intent["bound"] == 0
    _git_commit(tmp_path, "strategies/alpha_i01/screen_v2_upgrade_alpha_i01_v2.json")

    # Freeze v2 (simulated) binds the declared upgrade.
    (old / "規則單.md").write_text("sheet v2", encoding="utf-8")
    (old / "strategy.py").write_text("strategy v2", encoding="utf-8")
    new_sheet = sheet_sha256(old / "規則單.md")
    new_code = hashlib.sha256((old / "strategy.py").read_bytes()).hexdigest()
    rec = {"version": 2, "date": "2099-01-01", "frozen_at": "2099-01-01T00:00:00.000000+00:00",
           "sheet_sha256": new_sheet, "code_sha256": new_code,
           "screen_v2": {"family_id": "alpha", "classification": "B",
                         "family_source_evidence": FAMILY_SOURCE, "source_evidence": EVIDENCE}}
    bind_frozen_version(old, "EURUSD", rec, ledger_path=ledger_path,
                        validation_log=tmp_path / "validation.log")
    payload = json.loads((old / "凍結.json").read_text(encoding="utf-8"))
    (old / "凍結.json").write_text(json.dumps({"current": rec, "history": payload["history"] + [rec]}),
                                  encoding="utf-8")

    # What screen/core.py does on the v2 submission: register (idempotent), revalidate, reserve.
    fingerprints = {"sheet_sha256": new_sheet, "code_sha256": new_code}
    db.register_family("EURUSD", "alpha", "B", FAMILY_SOURCE, version_evidence=EVIDENCE,
                       strategy_code="alpha_i01", version_id="alpha_i01:v2", freeze_fingerprints=fingerprints)
    assert validate_registered_upgrade(old, "EURUSD", ledger_path=ledger_path)["from_version_id"] == "alpha_i01:v1"
    reservation = db.reserve_first_round("EURUSD", "alpha", "alpha_i01:v2", "screen-v2", fingerprints,
                                         snapshot_for_submission())
    assert reservation.family_n == 1 and _reservation_rows(ledger_path) == 1
    assert db.first_round_reservation("EURUSD", "alpha", "alpha_i01:v1") is None


def test_ensure_family_leaves_existing_family_alone(tmp_path, monkeypatch):
    from fx.screen.v2_upgrade import ensure_family_registered
    old, sheet_hash, code_hash, db = _setup_family(tmp_path, monkeypatch)
    before = db.get_family("EURUSD", "alpha")
    assert ensure_family_registered(old, "EURUSD", ledger_path=tmp_path / "family.sqlite3") is False
    assert db.get_family("EURUSD", "alpha") == before and len(before["versions"]) == 1


def test_ensure_family_refuses_legacy_freeze_without_screen_v2(tmp_path, monkeypatch):
    from fx.screen.v2_upgrade import ensure_family_registered
    from fx.data import config as data_config
    monkeypatch.setattr(data_config, "ROOT", tmp_path)
    old = tmp_path / "strategies" / "alpha_i01"
    _old_freeze(old)
    payload = json.loads((old / "凍結.json").read_text(encoding="utf-8"))
    payload["current"].pop("screen_v2")
    (old / "凍結.json").write_text(json.dumps(payload), encoding="utf-8")
    ledger_path = tmp_path / "family.sqlite3"
    with pytest.raises(LineageError, match="v2 provenance"):
        ensure_family_registered(old, "EURUSD", ledger_path=ledger_path)
    assert not ledger_path.exists()
