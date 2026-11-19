from __future__ import annotations

import copy
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.regime.labels_v2 import build_context, build_labels, session_category


@pytest.fixture
def cfg():
    root = Path(__file__).resolve().parents[1]
    return yaml.safe_load((root / "config/regime_v2.yaml").read_text(encoding="utf-8"))


def make_m1(start="2015-01-05T22:00:00Z", count=1200, *, source="fixture", resolution="ns", invalid=()):
    ts = pd.date_range(start, periods=count, freq="min", tz="UTC").as_unit(resolution)
    i = np.arange(count)
    mid = 1.1 + i * 0.00001 + 0.0002 * np.sin(i / 13)
    rows = pd.DataFrame({"time": ts, "bid_close": mid - 0.00005, "ask_close": mid + 0.00005,
                         "bid_open": mid - 0.00005, "ask_open": mid + 0.00005,
                         "bid_high": mid + 0.0001, "ask_high": mid + 0.0002,
                         "bid_low": mid - 0.0002, "ask_low": mid - 0.0001,
                         "volume": 1.0, "source": source})
    if invalid:
        rows.loc[list(invalid), ["bid_close", "ask_close"]] = np.nan
    return rows


def tiny_cfg(cfg):
    out = copy.deepcopy(cfg)
    out["features"]["lookback_bars"] = 2
    out["thresholds"]["history_bars"] = 3
    out["thresholds"]["minimum_prior_values"] = 2
    return out


def test_h4_buckets_are_complete_in_us_and_ns_inputs_and_do_not_project_future(cfg):
    c = tiny_cfg(cfg)
    ns = make_m1(count=960, resolution="ns")
    us = ns.copy()
    us["time"] = us.time.dt.as_unit("us")
    left, right = build_context(ns, c), build_context(us, c)
    pd.testing.assert_frame_equal(left, right)
    assert len(left) == 4
    prefix = build_context(ns.iloc[:151], c)
    # A partially observed H4 bucket has a nominal future close and is never emitted.
    assert prefix.empty
    assert (left.close_time <= ns.time.max() + pd.Timedelta(minutes=1)).all()


def test_short_input_returns_null_labels_with_typed_empty_context_and_no_partial_m15(cfg):
    c = tiny_cfg(cfg)
    short = make_m1(start="2015-01-05T22:00:00Z", count=180)
    m1_labels = build_labels(short, "M1", c)
    assert len(m1_labels) == 180
    assert m1_labels.quadrant.isna().all()
    assert m1_labels.context_age.isna().all()
    assert str(m1_labels.context_age.dtype) == "timedelta64[ns]"
    assert str(m1_labels.context_close_time.dtype) == "datetime64[ns, UTC]"
    partial = make_m1(start="2015-01-05T22:00:00Z", count=14)
    assert build_labels(partial, "M15", c).empty


def test_v2_hard_year_allowlist_rejects_any_2014_or_2021_row(cfg):
    c = tiny_cfg(cfg)
    for timestamp in ("2014-12-31T23:59:00Z", "2021-01-01T00:00:00Z"):
        data = make_m1(start=timestamp, count=1)
        with pytest.raises(ValueError, match="only input rows from 2015 through 2020"):
            build_context(data, c)


def test_h4_features_have_causal_prefix_and_future_mutations_do_not_change_past(cfg):
    c = tiny_cfg(cfg)
    data = make_m1(count=240 * 14)
    full = build_context(data, c)
    cut = pd.Timestamp("2015-01-08T06:00:00Z")
    prefix = build_context(data.loc[data.time + pd.Timedelta(minutes=1) <= cut], c)
    cols = ["close_time", "trend_efficiency", "trend_threshold", "realized_volatility", "volatility_threshold", "quadrant"]
    pd.testing.assert_frame_equal(full.loc[full.close_time <= cut, cols].reset_index(drop=True),
                                  prefix.loc[prefix.close_time <= cut, cols].reset_index(drop=True))
    changed = data.copy()
    changed.loc[changed.time >= cut, ["bid_close", "ask_close"]] *= 1.7
    mutated = build_context(changed, c)
    pd.testing.assert_frame_equal(full.loc[full.close_time <= cut, cols].reset_index(drop=True),
                                  mutated.loc[mutated.close_time <= cut, cols].reset_index(drop=True))


def manual_context(close_times, segment=0):
    rows = []
    for i, close in enumerate(close_times):
        rows.append({"open_time": pd.Timestamp(close) - pd.Timedelta(hours=4), "close_time": pd.Timestamp(close),
                     "source": "fixture", "mid_close": 1.1, "trend_efficiency": 0.8 if i == 0 else np.nan,
                     "trend_threshold": 0.5, "realized_volatility": 0.1, "volatility_threshold": 0.2,
                     "trend_state": "strong" if i == 0 else None, "volatility_state": "low" if i == 0 else None,
                     "quadrant": "trend_strong_volatility_low" if i == 0 else None,
                     "session": "europe_only", "segment_id": segment, "source_segment_id": segment,
                     "complete": True, "quality_reason": "ok" if i == 0 else "insufficient_history"})
    return pd.DataFrame(rows)


def test_projection_keeps_latest_null_context_instead_of_falling_back(cfg):
    c = tiny_cfg(cfg)
    data = make_m1(start="2015-01-06T05:59:00Z", count=2)
    context = manual_context(["2015-01-06T02:00:00Z", "2015-01-06T06:00:00Z"])
    labels = build_labels(data, "M1", c, context=context)
    row = labels.loc[labels.close_time == pd.Timestamp("2015-01-06T06:01:00Z")].iloc[0]
    assert pd.isna(row.quadrant)
    assert row.context_close_time == pd.Timestamp("2015-01-06T06:00:00Z")
    assert row.quality_reason == "insufficient_history"
    assert labels.columns.is_unique


def test_target_invalid_mid_h4_prevents_old_context_from_reviving(cfg):
    c = tiny_cfg(cfg)
    # Old H4 context is fresh by age, but a target M1 reset increments its segment.
    data = make_m1(start="2015-01-06T02:00:00Z", count=180, invalid=[30])
    context = manual_context(["2015-01-06T02:00:00Z"], segment=0)
    labels = build_labels(data, "M1", c, context=context)
    after_reset = labels.loc[labels.close_time == pd.Timestamp("2015-01-06T02:32:00Z")].iloc[0]
    assert pd.isna(after_reset.quadrant)
    assert after_reset.quality_reason == "segment_mismatch"


def test_h4_source_change_and_invalid_price_increment_segment(cfg):
    c = tiny_cfg(cfg)
    data = make_m1(count=240 * 8, invalid=[240 * 4 + 20])
    data.loc[data.index >= 240 * 6, "source"] = "second-source"
    context = build_context(data, c)
    assert context.segment_id.is_monotonic_increasing
    assert context.segment_id.max() >= 2
    assert context.loc[context.quality_reason == "invalid_price", "quadrant"].isna().all()
    assert context.loc[context.quality_reason == "source_change", "quadrant"].isna().all()


def test_london_and_new_york_dst_switches_are_independent():
    # Before US spring-forward, 12:00 UTC is 07:00 New York (closed); after it,
    # the same instant is 08:00 (open), while London remains open in both weeks.
    assert session_category("2015-03-03T12:00:00Z") == "europe_only"
    assert session_category("2015-03-15T12:00:00Z") == "europe_united_states_overlap"
    # London has not switched yet on the US transition date.
    assert session_category("2015-03-08T12:00:00Z") == "europe_united_states_overlap"


@pytest.mark.parametrize("timestamp,expected", [
    ("2015-03-27T07:30:00Z", "asia_only"),
    ("2015-03-30T07:30:00Z", "asia_europe_overlap"),
    ("2015-10-26T07:30:00Z", "asia_only"),
    ("2015-10-30T12:30:00Z", "europe_united_states_overlap"),
    ("2015-11-02T12:30:00Z", "europe_only"),
    # Europe 08:00/17:00 local are half-open; London is on GMT on these dates.
    ("2015-01-05T07:59:00Z", "asia_only"),
    ("2015-01-05T08:00:00Z", "asia_europe_overlap"),
    ("2015-01-05T16:59:00Z", "europe_united_states_overlap"),
    ("2015-01-05T17:00:00Z", "united_states_only"),
    # New York 08:00/17:00 local are half-open on a winter date.
    ("2015-01-05T12:59:00Z", "europe_only"),
    ("2015-01-05T13:00:00Z", "europe_united_states_overlap"),
    ("2015-01-05T21:59:00Z", "united_states_only"),
    ("2015-01-05T22:00:00Z", "off_session"),
])
def test_dst_independent_weeks_and_local_half_open_boundaries(timestamp, expected):
    assert session_category(timestamp) == expected


def test_build_labels_vectorized_sessions_match_local_wall_time_boundaries(cfg):
    c = tiny_cfg(cfg)
    # M1 opens one minute before the target close instants under test.
    closes = pd.to_datetime(["2015-03-27T07:30:00Z", "2015-03-30T07:30:00Z",
                             "2015-10-30T12:30:00Z", "2015-11-02T12:30:00Z"], utc=True)
    opens = closes - pd.Timedelta(minutes=1)
    prices = np.array([1.1, 1.2, 1.3, 1.4])
    data = pd.DataFrame({"time": opens, "bid_close": prices - 0.0001, "ask_close": prices + 0.0001,
                         "source": "fixture"})
    labels = build_labels(data, "M1", c, context=pd.DataFrame(columns=["close_time"]))
    assert labels.session.tolist() == ["asia_only", "asia_europe_overlap",
                                       "europe_united_states_overlap", "europe_only"]
    assert labels.session.tolist() == [session_category(t) for t in closes]


def test_projection_session_uses_target_close_not_context_close(cfg):
    c = tiny_cfg(cfg)
    data = make_m1(start="2015-03-15T11:59:00Z", count=2)
    context = manual_context(["2015-03-15T11:00:00Z"])
    labels = build_labels(data, "M1", c, context=context)
    assert labels.iloc[-1].session == session_category(labels.iloc[-1].close_time)

