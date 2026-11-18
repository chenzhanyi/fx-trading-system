from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import yaml

from fx.regime import labels as regime_labels
from fx.regime.report import build_report, report_window
from fx.regime.service import _frozen_strategy_identity, label_symbol, load_config, read_labels


@pytest.fixture
def cfg():
    config = load_config()
    # Unit fixtures remain isolated from later reviewed activation of real labeling.
    config["enabled"] = False
    config.setdefault("report", {})["enabled"] = False
    return config


def make_m1(start: str, count: int, *, source="source-a", prices=None, skip=()):
    start = pd.Timestamp(start, tz="UTC") if pd.Timestamp(start).tzinfo is None else pd.Timestamp(start).tz_convert("UTC")
    rows = []
    skip = set(skip)
    for i in range(count):
        if i in skip:
            continue
        ts = start + pd.Timedelta(minutes=i)
        mid = float(prices[i]) if prices is not None else 100.0 + .004 * i + .15 * np.sin(i / 6) + .03 * np.sin(i / 2)
        rows.append({"time": ts, "bid_open": mid - .01, "bid_high": mid - .005, "bid_low": mid - .015,
                     "bid_close": mid - .01, "ask_open": mid + .01, "ask_high": mid + .015,
                     "ask_low": mid + .005, "ask_close": mid + .01, "volume": 1.0, "source": source})
    return pd.DataFrame(rows)


def small_config(cfg):
    out = copy.deepcopy(cfg)
    out["scope"]["warmup"]["target_bars_before_start"] = 12
    out["features"]["lookback_bars"] = 2
    out["thresholds"]["history_bars"] = 8
    out["thresholds"]["minimum_prior_values"] = 5
    return out


@pytest.mark.parametrize("timestamp,expected", [
    ("2026-01-01T00:00:00Z", "asia_only"),
    ("2026-01-01T07:00:00Z", "asia_europe_overlap"),
    ("2026-01-01T09:00:00Z", "europe_only"),
    ("2026-01-01T13:00:00Z", "europe_united_states_overlap"),
    ("2026-01-01T16:00:00Z", "united_states_only"),
    ("2026-01-01T22:00:00Z", "off_session"),
])
def test_session_boundaries_are_fixed_utc(timestamp, expected):
    assert regime_labels.session_category(timestamp) == expected


def test_m1_pipeline_is_causal_and_repeatable(cfg):
    data = make_m1("2014-12-31T19:00:00Z", 300 + 80)
    full = regime_labels.build_labels(data, "M1", config=cfg)
    cutoff = pd.Timestamp("2015-01-01T00:40:00Z")
    prefix = data.loc[data["time"] + pd.Timedelta(minutes=1) <= cutoff]
    truncated = regime_labels.build_labels(prefix, "M1", config=cfg)
    left = full.loc[full["close_time"] <= cutoff].reset_index(drop=True)
    right = truncated.loc[truncated["close_time"] <= cutoff].reset_index(drop=True)
    pd.testing.assert_frame_equal(left, right)
    repeated = regime_labels.build_labels(data, "M1", config=cfg)
    pd.testing.assert_frame_equal(full, repeated)
    assert full["quadrant"].notna().any()
    assert not (full["close_time"] >= pd.Timestamp("2024-01-01T00:00:00Z")).any()


def test_future_prices_cannot_change_prior_labels(cfg):
    data = make_m1("2014-12-31T19:00:00Z", 300 + 80)
    cut = pd.Timestamp("2015-01-01T00:30:00Z")
    baseline = regime_labels.build_labels(data, "M1", config=cfg)
    changed = data.copy()
    after = changed["time"] > cut
    for column in ("bid_close", "ask_close", "bid_open", "ask_open", "bid_high", "ask_high", "bid_low", "ask_low"):
        changed.loc[after, column] = changed.loc[after, column] * 1.8
    modified = regime_labels.build_labels(changed, "M1", config=cfg)
    cols = ["close_time", "trend_efficiency", "trend_threshold", "realized_volatility",
            "volatility_threshold", "quadrant", "session", "quality_reason"]
    pd.testing.assert_frame_equal(baseline.loc[baseline.close_time <= cut, cols].reset_index(drop=True),
                                  modified.loc[modified.close_time <= cut, cols].reset_index(drop=True))


def test_gap_is_marked_without_resetting_history(cfg):
    # Remove one M1 minute after labels have warmed; the next valid bar still has a quadrant.
    data = make_m1("2014-12-31T19:00:00Z", 300 + 300, skip=[300 + 100])
    labels = regime_labels.build_labels(data, "M1", config=cfg)
    gap_rows = labels.loc[labels["gap_since_previous_valid_bar"]]
    assert len(gap_rows) == 1
    row = gap_rows.iloc[0]
    assert row["quality_reason"] == "gap_since_previous_valid_bar"
    assert pd.notna(row["quadrant"])


def test_source_change_and_invalid_price_reset_feature_history(cfg):
    data = make_m1("2014-12-31T19:00:00Z", 300 + 300)
    switch_i = 300 + 100
    data.loc[data.index >= switch_i, "source"] = "source-b"
    bad_i = 300 + 220
    data.loc[bad_i, ["bid_close", "ask_close"]] = np.nan
    labels = regime_labels.build_labels(data, "M1", config=cfg)
    source_time = data.loc[switch_i, "time"] + pd.Timedelta(minutes=1)
    source_row = labels.loc[labels["close_time"] == source_time].iloc[0]
    assert source_row["quality_reason"] == "source_change"
    assert pd.isna(source_row["quadrant"])
    bad_time = data.loc[bad_i, "time"] + pd.Timedelta(minutes=1)
    bad_row = labels.loc[labels["close_time"] == bad_time].iloc[0]
    assert bad_row["quality_reason"] == "invalid_price"
    assert pd.isna(bad_row["quadrant"])


def test_duplicate_and_unaligned_m1_timestamps_refuse(cfg):
    data = make_m1("2014-12-31T18:00:00Z", 10)
    duplicate = pd.concat([data, data.iloc[[0]]], ignore_index=True)
    with pytest.raises(ValueError, match="duplicate M1 timestamp"):
        regime_labels.build_labels(duplicate, "M1", config=cfg)
    shifted = data.copy()
    shifted.loc[0, "time"] += pd.Timedelta(seconds=30)
    with pytest.raises(ValueError, match="exact minute"):
        regime_labels.build_labels(shifted, "M1", config=cfg)


def test_m15_incomplete_and_hidden_invalid_m1_are_not_observations(cfg):
    c = small_config(cfg)
    warm_start = pd.Timestamp("2014-12-31T20:45:00Z")
    scope_start = pd.Timestamp("2015-01-01T00:00:00Z")
    rows = []
    # Twelve complete warmup M15 buckets.
    rows.append(make_m1(warm_start.isoformat(), 12 * 15))
    # One incomplete bucket (14/15) is null and excluded from the valid-feature window.
    rows.append(make_m1((scope_start - pd.Timedelta(minutes=15)).isoformat(), 14))
    # A complete next bucket follows the incomplete one.
    rows.append(make_m1(scope_start.isoformat(), 15))
    # Complete bucket containing an invalid intermediate close: resample's last close is valid,
    # but the output must remain invalid because one contributing M1 price was bad.
    bad = make_m1((scope_start + pd.Timedelta(minutes=15)).isoformat(), 15)
    bad.loc[bad.index == 7, ["bid_close", "ask_close"]] = np.nan
    rows.append(bad)
    data = pd.concat(rows, ignore_index=True)
    labels = regime_labels.build_labels(data, "M15", config=c)
    partial = labels.loc[labels["quality_reason"] == "incomplete_resampled_bar"]
    assert len(partial) == 1
    after_partial = labels.loc[labels["close_time"] == scope_start + pd.Timedelta(minutes=15)].iloc[0]
    assert after_partial["gap_since_previous_valid_bar"]
    assert pd.notna(after_partial["trend_efficiency"])
    invalid_bucket = labels.loc[labels["close_time"] == scope_start + pd.Timedelta(minutes=30)].iloc[0]
    assert invalid_bucket["quality_reason"] == "invalid_price"
    assert pd.isna(invalid_bucket["quadrant"])


def test_half_open_close_boundary_excludes_last_2023_m1_bar(cfg):
    warm = make_m1("2014-12-31T19:00:00Z", 300)
    last = make_m1("2023-12-31T23:59:00Z", 1)
    labels = regime_labels.build_labels(pd.concat([warm, last], ignore_index=True), "M1", config=cfg)
    # The final warmup M1 bar closes exactly at the inclusive label start;
    # the 2023-12-31 23:59 bar closes at the exclusive 2024 boundary.
    assert len(labels) == 1
    assert labels.iloc[0]["close_time"] == pd.Timestamp("2015-01-01T00:00:00Z")
    assert not (labels["close_time"] == pd.Timestamp("2024-01-01T00:00:00Z")).any()


def test_report_does_not_backfill_an_older_quadrant_and_drawdown_is_group_local():
    labels = pd.DataFrame([
        {"close_time": "2015-01-01T10:00:00Z", "quadrant": "trend_strong_volatility_low",
         "session": "asia_only", "quality_reason": "ok"},
        {"close_time": "2015-01-01T11:00:00Z", "quadrant": None,
         "session": "asia_only", "quality_reason": "insufficient_history"},
    ])
    trades = [
        {"entry_time": "2015-01-01T10:10:00Z", "exit_time": "2015-01-01T10:30:00Z", "pnl_usd": 10.0, "exit_reason": "target"},
        {"entry_time": "2015-01-01T10:40:00Z", "exit_time": "2015-01-01T10:50:00Z", "pnl_usd": -15.0, "exit_reason": "target"},
        {"entry_time": "2015-01-01T11:30:00Z", "exit_time": "2015-01-01T11:40:00Z", "pnl_usd": 5.0, "exit_reason": "target"},
    ]
    out = build_report(trades, labels, strategy="fixture", symbol="EURUSD", timeframe="M1",
                       symbol_spec={"pip_size": 1.0, "contract_size": 1.0}, lots=1,
                       start="2015-01-01T00:00Z", end="2015-01-02T00:00Z")
    by_key = {(r["quadrant"], r["session"]): r for r in out["groups"]}
    strong = by_key[("trend_strong_volatility_low", "asia_only")]
    assert strong["trade_count"] == 2
    assert strong["max_drawdown_pips"] == 15.0
    assert by_key[("unlabeled", "asia_only")]["trade_count"] == 1
    assert out["reconciliation"]["trades_in_groups"] == 3


def test_report_normalizes_trade_microseconds_and_label_nanoseconds():
    labels = pd.DataFrame([{
        "close_time": pd.Series(pd.to_datetime(["2015-01-01T10:00:00Z"], utc=True)).dt.as_unit("ns").iloc[0],
        "quadrant": "trend_strong_volatility_low", "session": "london_only", "quality_reason": "ok",
    }])
    trades = [{
        "entry_time": pd.Series(pd.to_datetime(["2015-01-01T10:05:00Z"], utc=True)).dt.as_unit("us").iloc[0],
        "exit_time": pd.Series(pd.to_datetime(["2015-01-01T10:10:00Z"], utc=True)).dt.as_unit("us").iloc[0],
        "pnl_usd": 2.0, "exit_reason": "target",
    }]
    out = build_report(trades, labels, strategy="fixture", symbol="EURUSD", timeframe="M1",
                       symbol_spec={"pip_size": 1.0, "contract_size": 1.0}, lots=1,
                       start="2015-01-01T00:00Z", end="2015-01-02T00:00Z")
    assert out["groups"][0]["quadrant"] == "trend_strong_volatility_low"
    assert out["trade_count"] == 1


def test_report_accepts_only_forced_end_at_exclusive_end_and_handles_no_trades():
    labels = pd.DataFrame(columns=["close_time", "quadrant", "session", "quality_reason"])
    base = {"entry_time": "2015-01-01T10:00:00Z", "exit_time": "2015-01-02T00:00:00Z",
            "pnl_usd": 1.0, "exit_reason": "end_of_data"}
    out = build_report([base], labels, strategy="fixture", symbol="EURUSD", timeframe="M1",
                       symbol_spec={"pip_size": 1.0, "contract_size": 1.0}, lots=1,
                       start="2015-01-01T00:00Z", end="2015-01-02T00:00Z")
    assert out["trade_count"] == 1
    empty = build_report([], labels, strategy="fixture", symbol="EURUSD", timeframe="M1",
                         symbol_spec={"pip_size": 1.0, "contract_size": 1.0}, lots=1,
                         start="2015-01-01T00:00Z", end="2015-01-02T00:00Z")
    assert empty["trade_count"] == 0
    bad = dict(base, exit_time="2015-01-02T00:01:00Z")
    with pytest.raises(ValueError, match="outside"):
        build_report([bad], labels, strategy="fixture", symbol="EURUSD", timeframe="M1",
                     symbol_spec={"pip_size": 1.0, "contract_size": 1.0}, lots=1,
                     start="2015-01-01T00:00Z", end="2015-01-02T00:00Z")


def test_services_refuse_before_any_market_io_while_inactive(monkeypatch, cfg, tmp_path):
    config_path = tmp_path / "regime.yaml"
    config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    def forbidden(*_a, **_k):
        raise AssertionError("market I/O must not start")
    monkeypatch.setattr("fx.regime.service.store.m1_dir", forbidden)
    with pytest.raises(RuntimeError, match="inactive"):
        label_symbol("EURUSD", "M1", config_path=config_path, data_dir=tmp_path, output_root=tmp_path)


def test_label_service_rejects_end_after_2024_before_market_io(monkeypatch, cfg, tmp_path):
    cfg["enabled"] = True
    cfg["scope"]["label_interval"]["end_exclusive"] = "2025-01-01T00:00:00Z"
    config_path = tmp_path / "regime.yaml"
    config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr("fx.regime.service.store.m1_dir",
                        lambda *_a, **_k: pytest.fail("must reject before market IO"))
    with pytest.raises(ValueError, match="end no later than 2024"):
        label_symbol("EURUSD", "M1", config_path=config_path, data_dir=tmp_path, output_root=tmp_path)


def test_read_labels_rejects_holdout_manifest_before_opening_file(cfg, tmp_path, monkeypatch):
    import fx.regime.service as service
    directory = tmp_path / "EURUSD" / "M1"
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps({
        "rules_hash": service.canonical_hash(cfg),
        "output_files": [{"year": 2024, "name": "2024.parquet", "file_sha256": "irrelevant"}],
    }), encoding="utf-8")
    monkeypatch.setattr(pd, "read_parquet", lambda *_a, **_k: pytest.fail("must reject before opening parquet"))
    with pytest.raises(RuntimeError, match="outside the configured output range"):
        read_labels("EURUSD", "M1", config=cfg, output_root=tmp_path)


def test_report_window_requires_v2_ruleset_for_nine_year_period(cfg):
    start, end = report_window(cfg)
    assert start == pd.Timestamp("2015-01-01T00:00Z")
    assert end == pd.Timestamp("2021-01-01T00:00Z")
    with pytest.raises(ValueError, match="requires a matching active"):
        report_window(cfg, v2_active=True, active_ruleset_id="legacy_five_gate_v1")
    with pytest.raises(ValueError, match="requires a matching active"):
        report_window(cfg, v2_active=True, active_ruleset_id="two_round_v2", classification="B")
    start, end = report_window(cfg, v2_active=True, active_ruleset_id="two_round_v2", classification="A")
    assert end == pd.Timestamp("2024-01-01T00:00Z")


def test_report_frozen_identity_includes_dependency_fingerprint_and_detects_change(tmp_path):
    target = SimpleNamespace(dir=tmp_path, version=7, sheet_sha256="sheet-hash", code_sha256="code-hash")
    freeze = {"current": {"version": 7, "sheet_sha256": "sheet-hash", "code_sha256": "code-hash",
                           "deps": {"combined": "deps-hash"}}}
    path = tmp_path / "凍結.json"
    path.write_text(json.dumps(freeze), encoding="utf-8")
    assert _frozen_strategy_identity(target) == {"version": 7, "sheet_sha256": "sheet-hash",
                                                "code_sha256": "code-hash", "deps_sha256": "deps-hash"}
    freeze["current"]["deps"]["combined"] = "changed-deps"
    path.write_text(json.dumps(freeze), encoding="utf-8")
    assert _frozen_strategy_identity(target)["deps_sha256"] == "changed-deps"
    freeze["current"]["sheet_sha256"] = "changed-sheet"
    path.write_text(json.dumps(freeze), encoding="utf-8")
    with pytest.raises(RuntimeError, match="differs from loaded target"):
        _frozen_strategy_identity(target)
