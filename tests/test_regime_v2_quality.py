from __future__ import annotations

import copy
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.regime.quality_v2 import evaluate_quality


def cfg():
    root = Path(__file__).resolve().parents[1]
    return yaml.safe_load((root / "config/regime_v2.yaml").read_text(encoding="utf-8"))


def quality_cfg():
    out = copy.deepcopy(cfg())
    out["quality_acceptance"]["future_metric"]["horizon_valid_H4_bars"] = 2
    out["quality_acceptance"]["future_metric"]["minimum_samples_per_state"] = 1
    out["quality_acceptance"]["future_metric"]["minimum_mean_ratio"] = 0
    out["quality_acceptance"]["future_metric"]["minimum_mean_difference"] = -1
    out["quality_acceptance"]["quadrant_occupancy"]["minimum_fraction_each"] = 0
    out["quality_acceptance"]["quadrant_occupancy"]["maximum_fraction_each"] = 1
    out["quality_acceptance"]["segment_length"]["minimum_median_bars"] = 1
    return out


def contexts(times, prices, *, complete=None, valid=None, segments=None, quadrants=None):
    n = len(times)
    complete = [True] * n if complete is None else complete
    valid = complete if valid is None else valid
    segments = [0] * n if segments is None else segments
    quadrants = ["trend_strong_volatility_low"] * n if quadrants is None else quadrants
    return pd.DataFrame({
        "close_time": pd.to_datetime(times, utc=True), "mid_close": prices,
        "complete": complete, "valid_observation": valid, "segment_id": segments,
        "quadrant": quadrants,
    })


def labels(times):
    quadrants = ["trend_strong_volatility_high", "trend_strong_volatility_low",
                 "trend_weak_volatility_high", "trend_weak_volatility_low"]
    rows = []
    for i, time in enumerate(times):
        rows.append({"close_time": pd.Timestamp(time), "quadrant": quadrants[i % 4],
                     "context_segment_id": 0})
    return pd.DataFrame(rows)


def test_future_horizon_skips_incomplete_h4_and_keeps_weekend_gap():
    c = quality_cfg()
    ctx = contexts([
        "2015-01-05T00:00Z", "2015-01-05T04:00Z", "2015-01-05T08:00Z",
        "2015-01-09T20:00Z", "2015-01-12T00:00Z", "2015-01-12T04:00Z",
        "2015-01-12T08:00Z", "2015-01-12T12:00Z"],
        [1.0, 1.1, 1.2, 1.3, 1.2, 1.4, 1.3, 1.5],
        complete=[True, True, False, True, True, True, True, True],
        valid=[True, True, False, True, True, True, True, True],
        quadrants=["trend_strong_volatility_low", "trend_weak_volatility_low", None,
                   "trend_strong_volatility_low", "trend_weak_volatility_low",
                   "trend_strong_volatility_low", "trend_weak_volatility_low",
                   "trend_strong_volatility_low"])
    report = evaluate_quality(ctx, labels(ctx.close_time), c, "EURUSD")
    metric = report["future_metrics"]
    # Effective close index 0 looks through the incomplete H4; weekend spacing is allowed.
    assert metric["strong_count"] > 0
    assert metric["weak_count"] > 0
    assert report["gate_reasons"]["future_trend_separation"] == "passed"
    assert "m15_projection_descriptive" in report["segment_length"]


def test_future_er_means_match_hand_calculated_two_bar_paths():
    c = quality_cfg()
    ctx = contexts(["2015-01-05T00:00Z", "2015-01-05T04:00Z",
                    "2015-01-12T00:00Z", "2015-01-12T04:00Z"],
                   [1.0, 2.0, 4.0, 1.5],
                   quadrants=["trend_strong_volatility_low", "trend_weak_volatility_low",
                              "trend_strong_volatility_low", "trend_weak_volatility_low"])
    report = evaluate_quality(ctx, labels(ctx.close_time), c, "EURUSD")
    weak = abs(np.log(1.5 / 2.0)) / (abs(np.log(4.0 / 2.0)) + abs(np.log(1.5 / 4.0)))
    assert report["future_metrics"]["strong_mean"] == pytest.approx(1.0)
    assert report["future_metrics"]["weak_mean"] == pytest.approx(weak)
    assert report["future_metrics"]["mean_difference"] == pytest.approx(1.0 - weak)
    assert report["future_metrics"]["mean_ratio"] == pytest.approx(1.0 / weak)


def test_future_horizon_censors_at_segment_reset_and_2021_boundary():
    c = quality_cfg()
    ctx = contexts([
        "2020-12-31T04:00Z", "2020-12-31T08:00Z", "2020-12-31T12:00Z",
        "2020-12-31T16:00Z", "2020-12-31T20:00Z", "2021-01-01T00:00Z"],
        [1, 1.1, 1.2, 1.3, 1.4, 1.5], segments=[0, 0, 0, 1, 1, 1])
    report = evaluate_quality(ctx, labels(ctx.close_time), c, "EURUSD")
    # Rows after the exclusive 2021 boundary are excluded; reset prevents a 20-H4 window crossing.
    assert report["interval"]["end_exclusive"] == "2021-01-01T00:00:00+00:00"
    assert report["future_metrics"]["strong_count"] == 1
    assert report["future_metrics"]["weak_count"] == 0
    assert not report["passed"]


def test_h4_run_median_breaks_on_null_source_change_and_gap():
    c = quality_cfg()
    times = ["2015-01-05T00:00Z", "2015-01-05T04:00Z", "2015-01-05T08:00Z",
             "2015-01-05T12:00Z", "2015-01-05T20:00Z", "2015-01-06T00:00Z"]
    ctx = contexts(times, [1, 1.1, 1.2, 1.3, 1.4, 1.5], segments=[0, 0, 0, 0, 0, 1],
                   quadrants=["trend_strong_volatility_low"] * 6)
    report = evaluate_quality(ctx, labels(times), c, "EURUSD")
    assert report["segment_length"]["all_run_lengths_bars"] == [4, 1, 1]


def test_quadrant_occupancy_uses_nonnull_m15_rows_and_reports_nulls():
    c = quality_cfg()
    ctx = contexts([], [])
    m15 = pd.DataFrame({"close_time": pd.to_datetime([
        "2015-01-05T00:15Z", "2015-01-05T00:30Z", "2015-01-05T00:45Z",
        "2015-01-05T01:00Z", "2015-01-05T01:15Z"], utc=True),
        "quadrant": ["trend_strong_volatility_high", "trend_strong_volatility_low",
                     "trend_weak_volatility_high", "trend_weak_volatility_low", None],
        "context_segment_id": [0, 0, 0, 0, 0]})
    report = evaluate_quality(ctx, m15, c, "EURUSD")
    assert report["quadrant_occupancy"]["nonnull_count"] == 4
    assert report["quadrant_occupancy"]["null_count"] == 1
    assert all(value == 0.25 for value in report["quadrant_occupancy"]["fractions"].values())
