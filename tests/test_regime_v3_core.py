from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.regime import calendar_v3, labels_v3, quality_v3


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def config():
    return yaml.safe_load((ROOT / "config/regime_v3.yaml").read_text())


def _m1(start, periods, source="synthetic"):
    times = pd.date_range(start, periods=periods, freq="min", tz="UTC")
    value = np.exp(np.arange(periods) * 1e-7)
    return pd.DataFrame({"time": times, "bid_open": value, "bid_high": value, "bid_low": value,
                         "bid_close": value, "ask_open": value, "ask_high": value, "ask_low": value,
                         "ask_close": value, "source": source, "volume": 1.0})


def test_ols_oracle_and_degenerate_cases():
    closes = np.exp(0.01 * np.arange(120) + 0.02 * np.sin(np.arange(120)))
    x = np.arange(120, dtype=float)
    y = np.log(closes)
    xc = x - x.mean(); yc = y - y.mean()
    beta = xc @ yc / (xc @ xc)
    expected = abs(beta / np.sqrt(((yc - beta * xc) @ (yc - beta * xc) / 118) / (xc @ xc)))
    assert labels_v3._ols_abs_t(closes) == pytest.approx(expected)
    assert np.isnan(labels_v3._ols_abs_t(np.ones(120)))
    assert np.isnan(labels_v3._ols_abs_t(np.ones(119)))


def test_calendar_exact_five_percent_and_xau_closed_period(config):
    start = pd.Timestamp("2015-01-05T22:00:00Z")  # NY Monday 17:00
    end = start + pd.Timedelta(hours=4)
    expected = calendar_v3.expected_open_minutes(start, end, "EURUSD", "s", config)
    assert expected == 240
    observed = pd.date_range(start, end, freq="min", inclusive="left")[:-12]
    assert calendar_v3.completeness(start, end, observed, "EURUSD", "s", config)["complete"]
    observed = pd.date_range(start, end, freq="min", inclusive="left")[:-13]
    assert not calendar_v3.completeness(start, end, observed, "EURUSD", "s", config)["complete"]
    # NY Sunday 17:00–18:00 is closed for gold, so first H4 bucket has 180 expected minutes.
    sun_open = pd.Timestamp("2015-01-04T22:00:00Z")
    assert calendar_v3.expected_open_minutes(sun_open, sun_open + pd.Timedelta(hours=4), "XAUUSD", "s", config) == 180
    # NY Sunday night closure, and weekends, are not counted as expected minutes.
    fri_close = pd.Timestamp("2015-01-09T22:00:00Z")
    assert calendar_v3.expected_open_minutes(fri_close, fri_close + pd.Timedelta(hours=4), "EURUSD", "s", config) == 0
    gold_start = pd.Timestamp("2015-01-04T22:00:00Z")  # NY Sunday 17:00; 17–18 is closed
    gold_minutes = pd.date_range(gold_start, gold_start + pd.Timedelta(hours=4), freq="min", inclusive="left")
    assert calendar_v3.completeness(gold_start, gold_start + pd.Timedelta(hours=4), np.r_[gold_minutes[:60], gold_minutes[60:-9]],
                                    "XAUUSD", "s", config)["complete"]
    assert not calendar_v3.completeness(gold_start, gold_start + pd.Timedelta(hours=4), np.r_[gold_minutes[:60], gold_minutes[60:-10]],
                                        "XAUUSD", "s", config)["complete"]
    # Off-schedule timestamps cannot stand in for missing scheduled minutes.
    break_start = pd.Timestamp("2015-01-05T22:00:00Z")  # NY Monday 17:00
    off_schedule = pd.date_range(break_start, break_start + pd.Timedelta(hours=1), freq="min", inclusive="left")
    gold = calendar_v3.completeness(break_start, break_start + pd.Timedelta(hours=4), off_schedule,
                                    "XAUUSD", "s", config)
    assert gold["expected_open_minutes"] == 180 and gold["missing_open_minutes"] == 180 and not gold["complete"]


def test_calendar_closure_matches_exact_source_symbol(config):
    config["calendar"]["special_closures"] = [{"source": "feed-a", "symbol": "EURUSD",
        "start": "2015-01-05T22:00:00Z", "end": "2015-01-05T23:00:00Z"}]
    start = pd.Timestamp("2015-01-05T22:00:00Z")
    assert calendar_v3.expected_open_minutes(start, start + pd.Timedelta(hours=4), "EURUSD", "feed-a", config) == 180
    assert calendar_v3.expected_open_minutes(start, start + pd.Timedelta(hours=4), "EURUSD", "feed-b", config) == 240


def test_dst_grid_and_following_monday_are_new_york_17_aligned(config):
    # Span the spring transition and the following Monday to detect accumulated drift.
    frame = _m1("2015-03-06T22:00:00Z", 4 * 24 * 60)
    context = labels_v3.build_context(frame, config, symbol="EURUSD")
    assert any(row.close_time.tz_convert("America/New_York").date().isoformat() == "2015-03-09" for row in context.itertuples())
    monday_17 = pd.Timestamp("2015-03-09 17:00", tz="America/New_York")
    assert monday_17 in set(context.open_time)
    for row in context.itertuples():
        assert pd.Timedelta(0) < row.close_time - row.open_time <= pd.Timedelta(hours=4)
    fall = _m1("2015-10-30T21:00:00Z", 4 * 24 * 60)
    autumn_context = labels_v3.build_context(fall, config, symbol="EURUSD")
    monday_after_fall = pd.Timestamp("2015-11-02 17:00", tz="America/New_York")
    assert monday_after_fall in set(autumn_context.open_time)


def test_forward_ols_uses_next_120_only_and_auc_ties():
    values = np.exp(0.002 * np.arange(121) + 0.1 * np.sin(np.arange(121)))
    assert np.isfinite(labels_v3._ols_abs_t(values[1:]))
    assert np.isnan(labels_v3._ols_abs_t(values))
    assert quality_v3._auc(np.array([1.0, 2.0]), np.array([1.0, 1.0])) == pytest.approx(0.75)


def test_vfinal_does_not_call_trend_ols(monkeypatch, config):
    monkeypatch.setattr(labels_v3, "_ols_abs_t", lambda _: (_ for _ in ()).throw(AssertionError("OLS called")))
    n = 400
    frame = pd.DataFrame({"_feature_valid": True, "valid_observation": True, "segment_id": 1,
                          "mid_close": np.exp(np.arange(n) * 1e-4), "trend_efficiency": np.nan,
                          "trend_threshold": np.nan, "realized_volatility": np.nan,
                          "volatility_threshold": np.nan, "trend_state": None,
                          "volatility_state": None, "quadrant": None})
    result = labels_v3._make_features(frame, config, "v-final")
    assert result.trend_efficiency.isna().all()
    assert result.trend_threshold.isna().all()


def test_vfinal_volatility_matches_v2_exactly(config):
    n = 520
    closes = np.exp(np.cumsum(np.sin(np.arange(n)) * 1e-4 + 1e-5))
    frame = pd.DataFrame({"_feature_valid": True, "valid_observation": True, "segment_id": 1,
                          "mid_close": closes, "trend_efficiency": np.nan, "trend_threshold": np.nan,
                          "realized_volatility": np.nan, "volatility_threshold": np.nan,
                          "trend_state": None, "volatility_state": None, "quadrant": None})
    result = labels_v3._make_features(frame.copy(), config, "v-final")
    _, _, vol, volq = labels_v3.v2._features(closes, 20, 250, 200, .7)
    np.testing.assert_array_equal(result.realized_volatility.to_numpy(), vol)
    np.testing.assert_array_equal(result.volatility_threshold.to_numpy(), volq)


def test_trend_threshold_requires_200_prior_finite_values_and_tie_is_weak(monkeypatch, config):
    counter = iter(range(1, 1000))
    monkeypatch.setattr(labels_v3, "_ols_abs_t", lambda _: float(next(counter)))
    n = 321
    closes = np.exp(np.arange(n) * 1e-4 + np.sin(np.arange(n)) * 1e-5)
    frame = pd.DataFrame({"_feature_valid": True, "valid_observation": True, "segment_id": 1,
                          "mid_close": closes, "trend_efficiency": np.nan, "trend_threshold": np.nan,
                          "realized_volatility": np.nan, "volatility_threshold": np.nan,
                          "trend_state": None, "volatility_state": None, "quadrant": None})
    result = labels_v3._make_features(frame, config, "v3")
    assert np.isnan(result.trend_threshold.iloc[318])
    assert result.trend_threshold.iloc[319] == pytest.approx(140.3)
    # A feature equal to its prior threshold is classified weak (strict >).
    monkeypatch.setattr(labels_v3, "_ols_abs_t", lambda _: 1.0)
    tied = labels_v3._make_features(frame.copy(), config, "v3")
    assert tied.trend_threshold.iloc[319] == 1.0
    assert tied.trend_state.iloc[319] == "weak"


def test_trend_threshold_uses_last_250_finite_prior_values_excluding_current(monkeypatch, config):
    generated = []
    def feature(_):
        call = len(generated) + 1
        value = np.nan if call % 17 == 0 else (1e6 if call == 581 else float(call))
        generated.append(value)
        return value
    monkeypatch.setattr(labels_v3, "_ols_abs_t", feature)
    n = 700
    closes = np.exp(np.arange(n) * 1e-4 + np.sin(np.arange(n)) * 1e-5)
    frame = pd.DataFrame({"_feature_valid": True, "valid_observation": True, "segment_id": 1,
                          "mid_close": closes, "trend_efficiency": np.nan, "trend_threshold": np.nan,
                          "realized_volatility": np.nan, "volatility_threshold": np.nan,
                          "trend_state": None, "volatility_state": None, "quadrant": None})
    result = labels_v3._make_features(frame, config, "v3")
    prior = np.asarray([x for x in generated[:-1] if np.isfinite(x)])[-250:]
    expected = np.quantile(prior, .7, method="linear")
    assert result.trend_threshold.iloc[-1] == pytest.approx(expected)
    assert result.trend_efficiency.iloc[-1] == 1e6


def test_build_context_prefix_does_not_depend_on_future_rows(config):
    frame = _m1("2015-01-05T22:00:00Z", 8 * 60)
    prefix = labels_v3.build_context(frame.iloc[:4 * 60], config, symbol="EURUSD")
    whole = labels_v3.build_context(frame, config, symbol="EURUSD")
    pd.testing.assert_frame_equal(prefix.iloc[:1].reset_index(drop=True), whole.iloc[:1].reset_index(drop=True))


def test_forward_quality_uses_future_window_excluding_current_and_respects_segment(config):
    n = 123
    closes = np.exp(np.arange(n) * 1e-4 + .02 * np.sin(np.arange(n) / 3))
    times = pd.date_range("2020-12-11T00:00:00Z", periods=n, freq="4h")
    q = np.full(n, None, object); q[0] = "trend_strong_volatility_high"; q[1] = "trend_weak_volatility_high"
    context = pd.DataFrame({"close_time": times, "mid_close": closes, "quadrant": q,
        "segment_id": 1, "complete": True, "valid_observation": True})
    names = config["quadrants"]["labels"]
    labels = pd.DataFrame({"close_time": [times[0]] * 4, "quadrant": names})
    config["quality_acceptance"]["future_metric"]["minimum_samples_per_state"] = 1
    config["quality_acceptance"]["future_metric"]["minimum_mean_ratio"] = 0
    config["quality_acceptance"]["future_metric"]["minimum_mann_whitney_auc"] = 0
    result = quality_v3.evaluate_quality(context, labels, config, "EURUSD")
    expected_strong = labels_v3._ols_abs_t(closes[1:121])
    expected_weak = labels_v3._ols_abs_t(closes[2:122])
    assert result["future_metrics"]["strong_mean"] == pytest.approx(expected_strong)
    assert result["future_metrics"]["weak_mean"] == pytest.approx(expected_weak)
    assert result["future_metrics"]["mean_ratio"] == pytest.approx(expected_strong / expected_weak)
    assert result["future_metrics"]["mann_whitney_auc"] == (1.0 if expected_strong > expected_weak else 0.0)
    # A source/reset boundary blocks a candidate whose next 120 observations cross it.
    context.loc[60:, "segment_id"] = 2
    bounded = quality_v3.evaluate_quality(context, labels, config, "EURUSD")
    assert bounded["future_metrics"]["strong_count"] == 0
    assert bounded["future_metrics"]["weak_count"] == 0


def test_fully_missing_scheduled_bucket_is_present_as_null(config):
    first = _m1("2015-01-04T22:00:00Z", 240)
    last = _m1("2015-01-05T06:00:00Z", 240)
    frame = pd.concat([first, last], ignore_index=True)
    context = labels_v3.build_context(frame, config, symbol="EURUSD")
    missing = context.loc[context.open_time == pd.Timestamp("2015-01-05T02:00:00Z")]
    assert len(missing) == 1
    assert not bool(missing.iloc[0].valid_observation)
    assert missing.iloc[0].quality_reason == "scheduled_minute_missing"
    assert missing.iloc[0].missing_open_fraction == 1.0


def test_projection_does_not_fall_back_past_latest_null_context(config):
    m1 = _m1("2015-01-05T16:45:00Z", 15)
    close = pd.Timestamp("2015-01-05T17:00:00Z")
    context = pd.DataFrame([
        {"open_time": close - pd.Timedelta(hours=3), "close_time": close - pd.Timedelta(hours=2),
         "source": "synthetic", "source_segment_id": 0, "segment_id": 0, "mid_close": 1.0,
         "trend_efficiency": 2.0, "trend_threshold": 1.0, "realized_volatility": .1,
         "volatility_threshold": .05, "trend_state": "strong", "volatility_state": "high",
         "quadrant": "trend_strong_volatility_high", "session": "off_session", "complete": True,
         "valid_observation": True, "quality_reason": "ok"},
        {"open_time": close - pd.Timedelta(hours=2), "close_time": close - pd.Timedelta(hours=1),
         "source": "synthetic", "source_segment_id": 0, "segment_id": 0, "mid_close": np.nan,
         "trend_efficiency": np.nan, "trend_threshold": np.nan, "realized_volatility": np.nan,
         "volatility_threshold": np.nan, "trend_state": None, "volatility_state": None,
         "quadrant": None, "session": "off_session", "complete": False,
         "valid_observation": False, "quality_reason": "scheduled_minute_missing"},
    ])
    labels = labels_v3.build_labels(m1, "M15", config, context=context)
    assert len(labels) == 1
    assert pd.isna(labels.iloc[0].quadrant)
    assert labels.iloc[0].context_close_time == close - pd.Timedelta(hours=1)
    fallback = labels_v3.build_labels(m1, "M15", config, context=context.iloc[:1])
    assert fallback.iloc[0].quadrant == "trend_strong_volatility_high"
