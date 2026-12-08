from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fx.data import config as data_config
from fx.screen import core, v2, v2_rules
from fx.screen.v2_lineage import LineageLedger
from screen_util import CFG, SEGS, make_strategy, mark_tuned

H1, H2 = "1" * 64, "2" * 64
FAMILY_SOURCE = {"references": [{"uri": "synthetic:idea", "sha256": H1}]}
A_EVIDENCE = {"fixed_parameters": True, "no_result_driven_edits": True,
              "references": [{"uri": "synthetic:rules", "sha256": H2}]}


def _v2_snapshot():
    cfg = v2_rules.load_rules().config
    cfg["enabled"] = True
    rules = v2_rules.RulesSnapshot("two_round_v2", True, v2_rules.canonical_hash(cfg),
                                    v2_rules.canonical_json(cfg), "v2").as_dict()
    body = {"rules": rules, "legacy": {"config": CFG, "segments": SEGS}}
    return {**body, "snapshot_sha256": v2_rules.canonical_hash(body)}


def _series(classification: str, *, revision: int = 2):
    # Rules revision 2 (2026-11-23): A's cohort window is b_tune, the same six years as B.
    start, end = (("2015-01-01T00:00:00+00:00", "2024-01-01T00:00:00+00:00")
                  if classification == "A" and revision == 1 else
                  ("2015-01-01T00:00:00+00:00", "2021-01-01T00:00:00+00:00"))
    days = pd.date_range(start, end, freq="D", inclusive="left", tz="UTC")
    days = days[days.day_of_week < 5]
    rng = np.random.default_rng(9)
    return {"start": start, "end_exclusive": end, "unit": "weighted_expectancy_pips_by_utc_close_date",
            "daily": {day.strftime("%Y-%m-%d"): float(v) for day, v in zip(days, rng.normal(size=len(days)))}}


def _freeze_v2(directory: Path, family_id: str, classification: str):
    path = directory / "凍結.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["current"]["screen_v2"] = {"family_id": family_id, "classification": classification,
        "family_source_evidence": FAMILY_SOURCE, "source_evidence": A_EVIDENCE if classification == "A"
        else {**FAMILY_SOURCE, "tunable_parameters": True}}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if classification == "B":
        mark_tuned(directory, payload["current"]["version"])   # B 類須是調優批次的產物才能送篩
    return payload["current"]


def _record(code: str, freeze: dict, *, family: str, classification: str, rules_hash: str,
            series: dict, n: int = 40, status: str = "pending_cohort"):
    gates = ({"A1": {"status": "pass", "n_trades": n}, "A2": {"status": "pass"},
              "A3": {"status": "pass"},
              "A5": {"status": "pass", "n_trades": 12,
                     "validation_use": {"range": ["2021-01-01", "2024-01-01"], "passed": True}},
              "A4": {"status": status}}
             if classification == "A" else
             {"1": {"status": "pass", "n_trades": n}, "2": {"status": "pass"},
              "3": {"status": "pass"}, "4": {"status": "pass", "ratio": 0.8},
              "5": {"status": "pass", "validation_use": {"range": ["2021-01-01", "2024-01-01"],
                                                               "passed": True}},
              "correlation": {"status": status}})
    return {"code": code, "name": code, "version": freeze["version"],
            "sheet_sha256": freeze["sheet_sha256"], "code_sha256": freeze["code_sha256"],
            "symbol": "EURUSD", "timeframe": "H1", "ruleset_id": "two_round_v2",
            "rules_hash": rules_hash, "family_id": family, "family_n": 1,
            "lineage": {"family_id": family, "classification": classification, "family_n": 1},
            "statistical_passed": True, "candidate_passed": False,
            "passed": False, "first_round_passed": False, "stopped_at": "A4" if classification == "A" else "correlation",
            "correlation_series": series, "gates": gates,
            "cohort": {"cohort_id": "stale", "status": "pending_cohort"}}


def test_core_cohort_collects_existing_and_new_members_and_recovers_pointers(tmp_path, monkeypatch):
    strategies = tmp_path / "strategies"
    old_dir = make_strategy(strategies, "old_alpha")
    new_dir = make_strategy(strategies, "new_beta")
    old_freeze = _freeze_v2(old_dir, "old_alpha", "A")
    new_freeze = _freeze_v2(new_dir, "new_beta", "A")
    rules = _v2_snapshot()["rules"]
    old = _record("old_alpha", old_freeze, family="old_alpha", classification="A",
                  rules_hash=rules["config_sha256"], series=_series("A"), n=60)
    new = _record("new_beta", new_freeze, family="new_beta", classification="A",
                  rules_hash=rules["config_sha256"], series=old["correlation_series"], n=20)
    (old_dir / "篩選記錄.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    cohort_dir = tmp_path / "cohorts"
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"cohort_dir": str(cohort_dir)}})

    wrote, summary = core._finalize_v2_cohorts(
        {"new_beta": (new_dir, new)}, rules=rules, strategies_dir=strategies, summary_path=None)
    saved_old = json.loads((old_dir / "篩選記錄.json").read_text(encoding="utf-8"))
    saved_new = json.loads((new_dir / "篩選記錄.json").read_text(encoding="utf-8"))
    assert summary is None
    assert saved_old["cohort"]["status"] == "candidate" and saved_old["first_round_passed"] is True
    assert saved_new["statistical_passed"] is True and saved_new["candidate_passed"] is False
    assert saved_new["cohort"]["status"] == "redundant"
    assert "冗餘（被 old_alpha 取代" in saved_new["cohort"]["reason"]
    assert saved_new["stopped_at"] is None
    assert saved_old["cohort"]["cohort_id"] == saved_new["cohort"]["cohort_id"]

    # A retry with the same scored input recomputes the complete set and repairs
    # the exact same pointers without re-running any statistic or strategy.
    recovered, _ = core._finalize_v2_cohorts(
        {"new_beta": (new_dir, saved_new)}, rules=rules, strategies_dir=strategies, summary_path=None)
    assert recovered["old_alpha"]["cohort"]["cohort_id"] == saved_new["cohort"]["cohort_id"]
    assert recovered["new_beta"]["cohort"]["status"] == "redundant"


@pytest.mark.usefixtures("historical_class_a_screening")
@pytest.mark.parametrize("kind", ["A", "B"])
def test_rolling_scores_wait_for_all_members_and_publish_without_rescoring(tmp_path, monkeypatch, kind):
    from fx.operations.batches import BatchOperations

    strategies = tmp_path / "strategies"
    early, late, other = [make_strategy(strategies, code) for code in ("early", "late", "other")]
    freezes = {d.name: _freeze_v2(d, d.name, kind) for d in (early, late, other)}
    batch = "b"*64
    monkeypatch.setattr(BatchOperations, "screen_members", lambda _: {d.name: {"batch": batch} for d in (early, late)})
    snapshot = _v2_snapshot()
    rules = snapshot["rules"]
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1)
    calls = []
    def score(targets, *args, **kwargs):
        code = targets[0].code
        calls.append(code)
        record = _record(code, freezes[code], family=code, classification=kind, rules_hash=rules["config_sha256"],
                         series=_series(kind), n={"other": 10, "early": 30, "late": 90}[code])
        record["rules_snapshot"] = {"rules_config": rules["config"]}
        return {code: (record, None)}
    monkeypatch.setattr(v2, "screen_v2", score)
    log = tmp_path / "usage.log"
    def run(d):
        result = core.screen([d], ctx=ctx, rules_submission=snapshot, validation_log=log, request_id="job-" + d.name)
        assert d.name in result["records"], result.get("refused")
        return result

    run(early)
    first = core.read_record(early)
    assert first["statistical_passed"] and first["cohort"]["status"] == "pending_cohort"
    assert not first["first_round_passed"] and first["pending_batch_sha256"] == batch
    run(other)  # An unrelated score rebuilds the same symbol/class cohort.
    assert core.read_record(other)["first_round_passed"]
    assert core.read_record(early) == first
    run(late)
    run(early)  # Job recovery reuses statistics and keeps the comparison pending.
    assert calls == ["early", "other", "late"]
    ledger = log.read_bytes()
    with pytest.raises(core.ScreenRefused):
        core.finalize_batch_cohorts(strategies, "c"*64, {"early": 1, "late": 1})
    with pytest.raises(core.ScreenRefused):
        core.finalize_batch_cohorts(strategies, batch, {"early": 1, "late": 2})
    assert core.read_record(early)["pending_batch_sha256"] == batch
    result = core.finalize_batch_cohorts(strategies, batch, {"early": 1, "late": 1})
    assert result["early"]["cohort"]["status"] == "redundant" and result["late"]["first_round_passed"]
    assert result["early"]["cohort"]["cohort_id"] == result["late"]["cohort"]["cohort_id"]
    assert "pending_batch_sha256" not in core.read_record(late)
    assert core.finalize_batch_cohorts(strategies, batch, {"early": 1, "late": 1}) == result
    assert calls == ["early", "other", "late"] and log.read_bytes() == ledger


def test_core_same_version_retry_repairs_validation_log_without_runner(tmp_path, monkeypatch):
    strategies = tmp_path / "strategies"
    code = "b_retry"
    directory = make_strategy(strategies, code)
    frozen = _freeze_v2(directory, code, "B")
    snapshot = _v2_snapshot()
    rules_hash = snapshot["rules"]["config_sha256"]
    record = _record(code, frozen, family=code, classification="B", rules_hash=rules_hash,
                     series=_series("B"), n=20)
    record["gates"]["5"]["ran_at"] = "2026-11-19T00:00:00+00:00"
    record["validation_use"] = record["gates"]["5"]["validation_use"]
    (directory / "篩選記錄.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    cohort_dir, ledger_path = tmp_path / "cohorts", tmp_path / "family.sqlite3"
    monkeypatch.setattr(data_config, "settings", lambda: {"screen": CFG, "segments": SEGS,
        "backtest": {"warmup_days": 30, "initial_balance": 10000},
        "screen_v2": {"cohort_dir": str(cohort_dir), "family_ledger": str(ledger_path)}})
    log = tmp_path / "validation.log"
    marker = core.validation_pending_path(log, code, frozen["sheet_sha256"], frozen["code_sha256"])
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("pending")
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, data_dir=tmp_path, cache_dir=tmp_path / "cache", workers=1)
    monkeypatch.setattr(v2, "screen_v2", lambda *_args, **_kwargs: pytest.fail("retry must not rerun scorer"))

    result = core.screen([directory], ctx=ctx, rules_submission=snapshot, validation_log=log,
                         request_id="new-job-after-worker-restart")
    assert result["records"][code]["first_round_passed"] is True
    assert not marker.exists()
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and lines[1].split("\t")[1] == code

    # A second new job only reconciles idempotently; gate 5 is never run again.
    core.screen([directory], ctx=ctx, rules_submission=snapshot, validation_log=log,
                request_id="another-job-id")
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2
