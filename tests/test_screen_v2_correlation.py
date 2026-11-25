from __future__ import annotations

import json
import threading
import time

import numpy as np
import pandas as pd
import pytest

from fx.screen import v2_correlation as cohort
from fx.screen import corr as screen_corr


WINDOWS = {
    "A": {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2024-01-01T00:00:00Z"},
    "B": {"start": "2015-01-01T00:00:00Z", "end_exclusive": "2021-01-01T00:00:00Z"},
}
DAYS_BY_CLASS = {
    key: pd.date_range(value["start"], value["end_exclusive"], inclusive="left", freq="D", tz="UTC")
    for key, value in WINDOWS.items()
}
DAYS_BY_CLASS = {key: days[days.day_of_week < 5] for key, days in DAYS_BY_CLASS.items()}
DAYS = DAYS_BY_CLASS["A"]


def daily(values, classification="A"):
    return {day.strftime("%Y-%m-%d"): float(value) for day, value in zip(DAYS_BY_CLASS[classification], values)}


def member(code, values, *, ratio=None, n=40, stat=True, classification="B"):
    return {"code": code, "version_id": f"{code}:v1", "family_id": f"family-{code}",
            "sheet_sha256": f"sheet-{code}", "code_sha256": f"code-{code}",
            "symbol": "EURUSD", "classification": classification,
            "statistical_passed": stat, "ratio": ratio, "n_trades": n,
            "series": {**WINDOWS[classification],
                       "unit": "weighted_expectancy_pips_by_utc_close_date",
                       "daily": daily(values, classification)}}


def test_recomputes_full_cohort_independent_of_input_order_and_keeps_statistical_pass(tmp_path):
    rng = np.random.default_rng(142)
    x = rng.normal(size=len(DAYS))
    near = x + rng.normal(scale=0.01, size=len(DAYS))
    independent = rng.normal(size=len(DAYS))
    records = [member("alpha", x, ratio=0.8, n=25),
               member("beta", near, ratio=0.4, n=70),
               member("gamma", independent, ratio=0.6, n=40)]
    first = cohort.finalize_cohort("EURUSD", "B", records, rules_hash="rules-v1", window=WINDOWS["B"],
                                   cohort_dir=tmp_path)
    second = cohort.finalize_cohort("EURUSD", "B", list(reversed(records)), rules_hash="rules-v1",
                                    window=WINDOWS["B"], cohort_dir=tmp_path)
    assert first == second
    by_code = {row["code"]: row for row in first["members"]}
    assert by_code["alpha"]["candidate"] is True
    assert by_code["gamma"]["candidate"] is True
    assert by_code["beta"]["candidate"] is False
    assert by_code["beta"]["statistical_passed"] is True
    assert by_code["beta"]["status"] == "redundant"
    assert by_code["beta"]["selected_by"] == "alpha"


def test_b_priority_uses_ratio_then_trade_count_then_code(tmp_path):
    x = np.arange(len(DAYS), dtype=float)
    close = x + np.sin(x * 2.4)
    records = [member("aaa", x, ratio=0.5, n=20), member("bbb", close, ratio=0.7, n=10)]
    artifact = cohort.finalize_cohort("EURUSD", "B", records, rules_hash="r", window=WINDOWS["B"],
                                      cohort_dir=tmp_path)
    by_code = {row["code"]: row for row in artifact["members"]}
    assert by_code["bbb"]["candidate"] is True
    assert by_code["aaa"]["selected_by"] == "bbb"


def test_a_uses_null_neighbor_ratio_as_zero_then_trades_and_code(tmp_path):
    x = np.arange(len(DAYS), dtype=float)
    close = x + np.sin(x * 2.4)
    records = [member("aaa", x, ratio=None, n=50, classification="A"),
               member("bbb", close, ratio=0.0, n=50, classification="A")]
    artifact = cohort.finalize_cohort("EURUSD", "A", records, rules_hash="r", window=WINDOWS["A"],
                                      cohort_dir=tmp_path)
    by_code = {row["code"]: row for row in artifact["members"]}
    assert by_code["aaa"]["candidate"] is True  # stable code tie break
    assert by_code["bbb"]["candidate"] is False


def test_previously_redundant_statistical_candidate_can_reenter_after_full_recompute(tmp_path):
    rng = np.random.default_rng(182)
    x = rng.normal(size=len(DAYS))
    y = x + rng.normal(scale=0.001, size=len(DAYS))
    initial = cohort.finalize_cohort(
        "EURUSD", "B", [member("alpha", x, ratio=0.8), member("beta", y, ratio=0.2)],
        rules_hash="r", window=WINDOWS["B"], cohort_dir=tmp_path)
    assert next(m for m in initial["members"] if m["code"] == "beta")["candidate"] is False
    updated = cohort.finalize_cohort(
        "EURUSD", "B", [member("beta", y, ratio=0.2)],
        rules_hash="r", window=WINDOWS["B"], cohort_dir=tmp_path)
    beta = updated["members"][0]
    assert beta["statistical_passed"] is True
    assert beta["candidate"] is True


def test_fixed_xau_anchor_is_always_first_and_never_a_candidate(tmp_path):
    x = np.arange(len(DAYS), dtype=float)
    noise = np.random.default_rng(9).normal(size=len(DAYS))
    records = [member("near", x + noise * 0.001, ratio=1.0, n=100),
               member("other", noise, ratio=0.0, n=10)]
    for row in records:
        row["symbol"] = "XAUUSD"
    anchor = {"code": cohort.LEGACY_ANCHOR, "source": "existing_frozen_record",
              "series_start": WINDOWS["B"]["start"], "series_end_exclusive": WINDOWS["B"]["end_exclusive"], "daily": daily(x, "B")}
    artifact = cohort.finalize_cohort("XAUUSD", "B", records, rules_hash="r", window=WINDOWS["B"],
                                      anchor=anchor, cohort_dir=tmp_path)
    by_code = {row["code"]: row for row in artifact["members"]}
    assert by_code["near"]["statistical_passed"] is True
    assert by_code["near"]["candidate"] is False
    assert by_code["near"]["selected_by"] == cohort.LEGACY_ANCHOR
    assert artifact["correlations"]["near"]["with"] == cohort.LEGACY_ANCHOR
    assert artifact["correlations"]["near"]["pearson"] > 0.7
    assert by_code["other"]["candidate"] is True
    assert all(row["code"] != cohort.LEGACY_ANCHOR for row in artifact["members"])


def test_missing_xau_anchor_fails_closed_without_replacing_current_artifact(tmp_path):
    path = tmp_path / "XAUUSD-A.json"
    previous = b'{"cohort_id":"old"}\n'
    path.write_bytes(previous)
    with pytest.raises(cohort.CorrelationCohortError, match="requires the fixed legacy anchor"):
        row = member("new", np.arange(len(DAYS)), classification="A")
        row["symbol"] = "XAUUSD"
        cohort.finalize_cohort("XAUUSD", "A", [row],
                               rules_hash="r", window=WINDOWS["A"], cohort_dir=tmp_path)
    assert path.read_bytes() == previous


def test_threshold_is_strict_greater_than_point_seven(tmp_path, monkeypatch):
    monkeypatch.setattr(cohort, "pearson", lambda *_: 0.7)
    x = np.arange(len(DAYS), dtype=float)
    candidate = member("candidate", x, classification="A")
    candidate["symbol"] = "XAUUSD"
    anchor = {"code": cohort.LEGACY_ANCHOR, "series_start": WINDOWS["A"]["start"],
              "series_end_exclusive": WINDOWS["A"]["end_exclusive"], "daily": daily(x)}
    artifact = cohort.finalize_cohort("XAUUSD", "A", [candidate], rules_hash="r", window=WINDOWS["A"],
                                      anchor=anchor, cohort_dir=tmp_path)
    assert artifact["members"][0]["candidate"] is True


@pytest.mark.parametrize("correlation, expected_candidate", [
    (0.7, True),
    (0.7 + 1e-12, True),
    (0.7 + 1e-3, False),
])
def test_a4_anchor_threshold_uses_float_tolerance(tmp_path, monkeypatch, correlation, expected_candidate):
    monkeypatch.setattr(cohort, "pearson", lambda *_: correlation)
    x = np.arange(len(DAYS), dtype=float)
    candidate = member("candidate", x, classification="A")
    candidate["symbol"] = "XAUUSD"
    anchor = {"code": cohort.LEGACY_ANCHOR, "series_start": WINDOWS["A"]["start"],
              "series_end_exclusive": WINDOWS["A"]["end_exclusive"], "daily": daily(x)}
    artifact = cohort.finalize_cohort("XAUUSD", "A", [candidate], rules_hash="r", window=WINDOWS["A"],
                                      anchor=anchor, cohort_dir=tmp_path)
    assert artifact["members"][0]["candidate"] is expected_candidate


@pytest.mark.parametrize("correlation, expected_candidate", [
    (0.7, True),
    (0.7 + 1e-12, True),
    (0.7 + 1e-3, False),
])
def test_a4_peer_threshold_uses_float_tolerance(tmp_path, monkeypatch, correlation, expected_candidate):
    monkeypatch.setattr(screen_corr, "pearson", lambda *_: correlation)
    x = np.arange(len(DAYS), dtype=float)
    records = [member("alpha", x, ratio=0.8, classification="A"),
               member("beta", x, ratio=0.2, classification="A")]
    artifact = cohort.finalize_cohort("EURUSD", "A", records, rules_hash="r", window=WINDOWS["A"],
                                      cohort_dir=tmp_path)
    by_code = {row["code"]: row for row in artifact["members"]}
    assert by_code["beta"]["candidate"] is expected_candidate


def test_published_artifact_is_idempotent_and_atomic(tmp_path):
    x = np.random.default_rng(22).normal(size=len(DAYS))
    rows = [member("one", x, classification="A")]
    first = cohort.finalize_cohort("EURUSD", "A", rows, rules_hash="r", window=WINDOWS["A"], cohort_dir=tmp_path)
    path = tmp_path / "EURUSD-A.json"
    content = path.read_bytes()
    second = cohort.finalize_cohort("EURUSD", "A", rows, rules_hash="r", window=WINDOWS["A"], cohort_dir=tmp_path)
    assert first == second
    assert path.read_bytes() == content
    with pytest.raises(ValueError, match="non-finite"):
        bad = member("bad", x, classification="A")
        bad["series"]["daily"][DAYS[2].strftime("%Y-%m-%d")] = float("nan")
        cohort.finalize_cohort("EURUSD", "A", [bad], rules_hash="r2", window=WINDOWS["A"], cohort_dir=tmp_path)
    assert path.read_bytes() == content


def test_current_candidate_requires_matching_cohort_pointer_and_fingerprints(tmp_path):
    strategy_dir = tmp_path / "strategies" / "alpha"
    strategy_dir.mkdir(parents=True)
    x = np.random.default_rng(6).normal(size=len(DAYS))
    row = member("alpha", x, classification="A")
    artifact = cohort.finalize_cohort("EURUSD", "A", [row], rules_hash="r", window=WINDOWS["A"],
                                      cohort_dir=tmp_path / "cohorts")
    record = {"version": 1, "sheet_sha256": "sheet-alpha", "code_sha256": "code-alpha",
              "symbol": "EURUSD", "family_id": "family-alpha", "passed": True,
              "first_round_passed": True, "ruleset_id": "two_round_v2", "rules_hash": "r",
              "lineage": {"classification": "A", "family_id": "family-alpha"},
              "cohort": {"cohort_id": artifact["cohort_id"], "rules_hash": "r", "symbol": "EURUSD",
                         "classification": "A", "status": "candidate", "candidate": True}}
    (strategy_dir / "篩選記錄.json").write_text(json.dumps(record), encoding="utf-8")
    ok, reason = cohort.is_current_candidate("alpha", "EURUSD", "family-alpha", "alpha:v1", "r",
                                             strategies_dir=tmp_path / "strategies",
                                             cohort_dir=tmp_path / "cohorts")
    assert (ok, reason) == (True, "current_candidate")
    record["cohort"]["cohort_id"] = "stale"
    (strategy_dir / "篩選記錄.json").write_text(json.dumps(record), encoding="utf-8")
    ok, reason = cohort.is_current_candidate("alpha", "EURUSD", "family-alpha", "alpha:v1", "r",
                                             strategies_dir=tmp_path / "strategies",
                                             cohort_dir=tmp_path / "cohorts")
    assert (ok, reason) == (False, "cohort_pointer_stale")


def test_candidate_proof_rejects_tampered_artifact_even_when_json_is_valid(tmp_path):
    strategy_dir = tmp_path / "strategies" / "alpha"
    strategy_dir.mkdir(parents=True)
    x = np.random.default_rng(66).normal(size=len(DAYS))
    artifact = cohort.finalize_cohort("EURUSD", "A", [member("alpha", x, classification="A")],
                                      rules_hash="r", window=WINDOWS["A"], cohort_dir=tmp_path / "cohorts")
    record = {"version": 1, "sheet_sha256": "sheet-alpha", "code_sha256": "code-alpha",
              "symbol": "EURUSD", "family_id": "family-alpha", "ruleset_id": "two_round_v2",
              "rules_hash": "r", "lineage": {"classification": "A", "family_id": "family-alpha"},
              "cohort": {"cohort_id": artifact["cohort_id"], "rules_hash": "r", "symbol": "EURUSD",
                         "classification": "A", "status": "candidate", "candidate": True}}
    (strategy_dir / "篩選記錄.json").write_text(json.dumps(record), encoding="utf-8")
    path = tmp_path / "cohorts" / "EURUSD-A.json"
    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["members"][0]["candidate"] = False
    path.write_text(json.dumps(tampered), encoding="utf-8")
    ok, reason = cohort.is_current_candidate("alpha", "EURUSD", "family-alpha", "alpha:v1", "r",
                                             strategies_dir=tmp_path / "strategies",
                                             cohort_dir=tmp_path / "cohorts")
    assert (ok, reason) == (False, "cohort_artifact_hash_mismatch")


def test_locked_api_requires_and_reuses_outer_cohort_lock(tmp_path):
    rows = [member("alpha", np.random.default_rng(72).normal(size=len(DAYS)), classification="A")]
    with pytest.raises(cohort.CorrelationCohortError, match="requires cohort_lock"):
        cohort.finalize_cohort_locked("EURUSD", "A", rows, rules_hash="r", window=WINDOWS["A"],
                                      cohort_dir=tmp_path)
    with cohort.cohort_lock("EURUSD", "A", cohort_dir=tmp_path):
        artifact = cohort.finalize_cohort_locked("EURUSD", "A", rows, rules_hash="r", window=WINDOWS["A"],
                                                  cohort_dir=tmp_path)
    assert artifact["cohort_id"]


def test_cohort_lock_serializes_updates_for_same_symbol_class(tmp_path):
    first_inside = threading.Event()
    release_first = threading.Event()
    second_inside = threading.Event()

    def first():
        with cohort.cohort_lock("EURUSD", "A", cohort_dir=tmp_path):
            first_inside.set()
            assert release_first.wait(2)

    def second():
        with cohort.cohort_lock("EURUSD", "A", cohort_dir=tmp_path):
            second_inside.set()

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    assert first_inside.wait(1)
    t2.start()
    time.sleep(0.05)
    assert not second_inside.is_set()
    release_first.set()
    t1.join(2)
    t2.join(2)
    assert second_inside.is_set()


def test_cohort_id_identity_is_partitioned_by_symbol_and_class(tmp_path):
    x = np.random.default_rng(44).normal(size=len(DAYS))
    rows = [member("one", x, classification="A")]
    b_rows = [member("one", np.random.default_rng(44).normal(size=len(DAYS)), classification="B")]
    a = cohort.finalize_cohort("EURUSD", "A", rows, rules_hash="r", window=WINDOWS["A"], cohort_dir=tmp_path)
    b = cohort.finalize_cohort("EURUSD", "B", b_rows, rules_hash="r", window=WINDOWS["B"], cohort_dir=tmp_path)
    assert a["cohort_id"] != b["cohort_id"]
    assert (tmp_path / "EURUSD-A.json").is_file()
    assert (tmp_path / "EURUSD-B.json").is_file()


def test_holdout_or_wrong_class_window_is_refused_before_publication(tmp_path):
    row = member("alpha", np.random.default_rng(2).normal(size=len(DAYS)), classification="A")
    with pytest.raises(ValueError, match="precommitted"):
        cohort.finalize_cohort("EURUSD", "A", [row], rules_hash="r",
                               window={"start": "2015-01-01T00:00:00Z", "end_exclusive": "2025-01-01T00:00:00Z"},
                               cohort_dir=tmp_path)
    assert not (tmp_path / "EURUSD-A.json").exists()
    # B never accepts A's revision-1 nine-year window.
    b_row = member("bravo", np.random.default_rng(3).normal(size=len(DAYS_BY_CLASS["B"])))
    with pytest.raises(ValueError, match="precommitted"):
        cohort.finalize_cohort("EURUSD", "B", [b_row], rules_hash="r", window=WINDOWS["A"],
                               cohort_dir=tmp_path)
    assert not (tmp_path / "EURUSD-B.json").exists()
