from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from fx.data import config as data_config
from fx.screen import core, v2
from fx.screen.v2_lineage import LineageLedger
from fx.screen.remote_worker import validate_spec
from test_screen_v2_core_cohort import _freeze_v2, _record, _series, _v2_snapshot
from screen_util import CFG, SEGS, make_strategy


def _settings(tmp_path):
    return {"screen": CFG, "segments": SEGS,
            "backtest": {"warmup_days": 30, "initial_balance": 10000},
            "screen_v2": {"cohort_dir": str(tmp_path / "cohorts"),
                           "family_ledger": str(tmp_path / "families.sqlite3")}}


def _symbols():
    return {"EURUSD": {"pip_size": 0.0001, "contract_size": 100000,
                       "min_lot": 0.01, "lot_step": 0.01}}


def _positive_yearly_run_many(specs, **_kwargs):
    results = []
    for spec in specs:
        start, end = pd.Timestamp(spec.start), pd.Timestamp(spec.end)
        final_year = (end - pd.Timedelta(nanoseconds=1)).year
        trades = []
        for year in range(start.year, final_year + 1):
            for day in range(2, 6):
                entry = pd.Timestamp(year=year, month=1, day=day, tz="UTC")
                trades.append({"entry_time": entry.isoformat(), "exit_time": (entry + pd.Timedelta(hours=1)).isoformat(),
                               "direction": "long", "lots": 1.0, "size_factor": 1.0,
                               "pnl_pips": 2.0, "pnl_usd": 20.0, "n_partials": 0,
                               "exit_reason": "target"})
        results.append({"trades": trades, "n_rejects": 0, "seconds": 0.0})
    return results


class _CapturedSpecs(Exception):
    pass


@pytest.mark.parametrize("classification,holdout_mismatch", [("B", False), ("B", True), ("A", False)])
def test_screen_v2_context_builds_scoped_remote_specs(tmp_path, monkeypatch, classification, holdout_mismatch):
    """Exercise _screen_v2_locked -> v2_context -> _spec, then the real worker validator."""
    strategies = tmp_path / "strategies"
    directory = make_strategy(strategies, f"context_{classification.lower()}_{int(holdout_mismatch)}")
    _freeze_v2(directory, f"context-family-{classification}-{holdout_mismatch}", classification)
    if classification == "B":
        frozen_path = directory / "凍結.json"
        frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
        frozen["current"]["screen_v2"]["source_evidence"] = {
            "tunable_parameters": True,
            "references": [{"uri": "synthetic:tunable", "sha256": "3" * 64}],
        }
        frozen_path.write_text(json.dumps(frozen, ensure_ascii=False), encoding="utf-8")
    host_segments = data_config.settings()["segments"]
    if holdout_mismatch:
        host_segments = {**host_segments, "holdout": ["2025-01-01", None]}
    settings = {**_settings(tmp_path), "segments": host_segments}
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    ctx = core.make_ctx(cfg=CFG, segments=host_segments, symbols=_symbols(), data_dir=tmp_path,
                        cache_dir=tmp_path / "cache", workers=1, progress=lambda *_: None)
    captured = []
    snapshot = _v2_snapshot()

    def capture_context(targets, _ctx, *, ctx_by_class, classifications, **_kwargs):
        target = targets[0]
        kind = classifications[target.code]
        class_ctx = ctx_by_class[kind]
        phases = (("tune", True), ("validate", False)) if kind == "B" else (("development", True),)
        for phase, cacheable in phases:
            spec = core._spec(class_ctx, target, phase, target.defaults, "data", None, 0.0,
                              f"synthetic {kind} {phase}", cacheable=cacheable)
            captured.append(spec)
            if kind == "B" and not holdout_mismatch:
                validate_spec(spec, host_segments, _symbols())
            else:
                assert spec.segments != host_segments
                with pytest.raises(ValueError, match="分段或緩存設定不符"):
                    validate_spec(spec, host_segments, _symbols())
        raise _CapturedSpecs

    monkeypatch.setattr(v2, "screen_v2", capture_context)
    with pytest.raises(_CapturedSpecs):
        core.screen([directory], ctx=ctx, rules_submission=snapshot,
                    validation_log=tmp_path / "validation.log", request_id="synthetic")
    if classification == "B" and not holdout_mismatch:
        assert [(pd.Timestamp(spec.start).year, pd.Timestamp(spec.end).year) for spec in captured] == [
            (2015, 2021), (2021, 2024)]
        assert all(spec.segments == host_segments for spec in captured)
    elif classification == "A":
        assert len(captured) == 1
        assert pd.Timestamp(captured[0].start).year == 2015
        assert pd.Timestamp(captured[0].end).year == 2024
        development = snapshot["rules"]["config"]["intervals"]["development"]
        expected_pair = [pd.Timestamp(development[key]).tz_convert("UTC").isoformat()
                         for key in ("start", "end_exclusive")]
        assert captured[0].segments == {
            "tune": expected_pair,
            "validate": expected_pair,
            "holdout": [snapshot["rules"]["config"]["intervals"]["holdout"]["start"], None],
        }


def test_core_screen_a_retries_after_worker_failure_with_same_family_n(tmp_path, monkeypatch):
    strategies = tmp_path / "strategies"
    directory = make_strategy(strategies, "entry_retry_a")
    frozen = _freeze_v2(directory, "entry-retry-family", "A")
    settings = _settings(tmp_path)
    monkeypatch.setattr(data_config, "settings", lambda: settings)
    ctx = core.make_ctx(cfg=CFG, segments=SEGS, symbols=_symbols(), data_dir=tmp_path,
                        cache_dir=tmp_path / "cache", workers=1, progress=lambda *_: None)
    snapshot = _v2_snapshot()
    seen = []

    def fail_before_scoring(specs, **kwargs):
        seen.append("job-1")
        raise RuntimeError("synthetic worker failure before scoring")

    monkeypatch.setattr(v2, "run_many", fail_before_scoring)
    with pytest.raises(RuntimeError, match="before scoring"):
        core.screen([directory], ctx=ctx, rules_submission=snapshot,
                    validation_log=tmp_path / "validation.log", request_id="job-1")
    assert not (directory / "篩選記錄.json").exists()

    def fake_runner(specs, **kwargs):
        seen.append("job-2")
        return _positive_yearly_run_many(specs, **kwargs)

    monkeypatch.setattr(v2, "run_many", fake_runner)
    out = core.screen([directory], ctx=ctx, rules_submission=snapshot,
                      validation_log=tmp_path / "validation.log", request_id="job-2")
    record = out["records"][directory.name]
    ledger = LineageLedger(settings["screen_v2"]["family_ledger"])
    assert seen[0] == "job-1" and len(seen) >= 2 and set(seen[1:]) == {"job-2"}
    assert ledger.family_n("EURUSD", "entry-retry-family") == 1
    assert record["family_n"] == 1
    assert record["lineage"]["classification"] == "A"
    assert record["gates"]["A1"]["status"] == "pass"
    assert record["gates"]["A2"]["status"] == "pass"
    assert record["gates"]["A3"]["status"] == "pass"


def _write_scored_a(directory: Path, code: str, family: str, n: int, rules_hash: str):
    frozen = _freeze_v2(directory, family, "A")
    record = _record(code, frozen, family=family, classification="A", rules_hash=rules_hash,
                     series=_series("A"), n=n, status="pending_cohort")
    record["gates"]["A1"]["n_trades"] = n
    path = directory / "篩選記錄.json"
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return record


def test_cohort_submission_order_is_stable_and_new_higher_rank_replaces_old(tmp_path, monkeypatch):
    snapshot = _v2_snapshot()
    rules_hash = snapshot["rules"]["config_sha256"]

    # Sequentially publish alpha, then add two more candidates. charlie has the
    # highest fixed trade-count priority and must replace alpha in the cohort.
    seq_root = tmp_path / "seq" / "strategies"
    alpha_dir = make_strategy(seq_root, "alpha_a")
    alpha = _write_scored_a(alpha_dir, "alpha_a", "family-alpha_a", 30, rules_hash)
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"cohort_dir": str(tmp_path / "seq" / "cohorts")}})
    first, _ = core._finalize_v2_cohorts({"alpha_a": (alpha_dir, alpha)}, rules=snapshot["rules"],
                                          strategies_dir=seq_root, summary_path=None)
    assert first["alpha_a"]["cohort"]["status"] == "candidate"
    records_seq = {"alpha_a": first["alpha_a"]}
    for code, n in (("bravo_a", 40), ("charlie_a", 50)):
        directory = make_strategy(seq_root, code)
        records_seq[code] = _write_scored_a(directory, code, f"family-{code}", n, rules_hash)
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"cohort_dir": str(tmp_path / "seq" / "cohorts")}})
    final_seq, _ = core._finalize_v2_cohorts(
        {code: (seq_root / code, records_seq[code]) for code in ("charlie_a", "bravo_a")},
        rules=snapshot["rules"], strategies_dir=seq_root, summary_path=None)
    assert final_seq["charlie_a"]["cohort"]["status"] == "candidate"
    assert final_seq["alpha_a"]["cohort"]["status"] == "redundant"

    # Rebuild the exact same cohort from a separate isolated directory while
    # passing records in reverse order; identity and membership must be equal.
    rev_root = tmp_path / "rev" / "strategies"
    records_rev = {}
    for code, n in (("alpha_a", 30), ("bravo_a", 40), ("charlie_a", 50)):
        directory = make_strategy(rev_root, code)
        records_rev[code] = _write_scored_a(directory, code, f"family-{code}", n, rules_hash)
    monkeypatch.setattr(data_config, "settings", lambda: {"screen_v2": {"cohort_dir": str(tmp_path / "rev" / "cohorts")}})
    final_rev, _ = core._finalize_v2_cohorts(
        {code: (rev_root / code, records_rev[code]) for code in ("charlie_a", "bravo_a", "alpha_a")},
        rules=snapshot["rules"], strategies_dir=rev_root, summary_path=None)

    seq_artifact = json.loads((tmp_path / "seq" / "cohorts" / "EURUSD-A.json").read_text())
    rev_artifact = json.loads((tmp_path / "rev" / "cohorts" / "EURUSD-A.json").read_text())
    assert seq_artifact["cohort_id"] == rev_artifact["cohort_id"]
    seq_candidates = {row["code"] for row in seq_artifact["members"] if row["candidate"]}
    rev_candidates = {row["code"] for row in rev_artifact["members"] if row["candidate"]}
    assert seq_candidates == rev_candidates == {"charlie_a"}
    assert final_rev["alpha_a"]["cohort"]["status"] == "redundant"
