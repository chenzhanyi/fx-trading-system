"""Q1 fixed UTC weekday/hour estimates: readiness, immutable release, and row provenance."""
from __future__ import annotations

import hashlib
import json

import numpy as np
import pandas as pd
import pytest

from fx.bridge.hourly_spread import (
    PROFILE_METHOD,
    WEEKDAY_INDEX,
    WEEKDAY_NAMES,
    apply_frozen_profile,
    build_real03_gap_spread_profile,
    freeze_profile,
    load_frozen_profile,
    load_profile_config,
    make_frozen_profile,
    profile_readiness,
    required_gap_buckets,
    profile_store_path,
)
from fx.data import config as data_config
from fx.bridge import hourly_spread


@pytest.fixture(scope="module")
def cfg_pair():
    # Schema-1 semantics (Real03 only) stay pinned on the archived v1 rule file;
    # the active schema-2 rule is covered by test_bridge_gap_spread_v2.py.
    cfg, digest = load_profile_config(hourly_spread.PROFILE_CONFIG_V1)
    sessions = {symbol: data_config.symbol(symbol)["session"] for symbol in cfg["symbols"]}
    return cfg, digest, sessions


def _synthetic_rows(cfg, session, *, omit_bucket=None):
    rows = []
    observation_start = pd.Timestamp(cfg["observations_start_utc"])
    required = required_gap_buckets(cfg, session)
    for key, _ in required.items():
        weekday_name, hour_s = key.split("/")
        weekday, hour = WEEKDAY_INDEX[weekday_name], int(hour_s)
        if key == omit_bucket:
            continue
        # Find an open minute in this UTC hour from the configured outage.
        start = pd.Timestamp(cfg["gap_start_utc"]).floor("min")
        end = pd.Timestamp(cfg["gap_end_exclusive_utc"])
        gap_grid = pd.date_range(start, end, freq="min", inclusive="left")
        gap_grid = gap_grid[(gap_grid.day_of_week == weekday) & (gap_grid.hour == hour)]
        open_grid = gap_grid[data_config_quality_open_mask(gap_grid, session)]
        assert len(open_grid)
        minute = int(open_grid[0].minute)
        first_day = observation_start.normalize()
        while first_day.day_of_week != weekday or first_day + pd.Timedelta(hours=hour, minutes=minute) < observation_start:
            first_day += pd.Timedelta(days=1)
        selected = 0
        for week in range(200):
            t = first_day + pd.Timedelta(hours=hour, minutes=minute, weeks=week)
            if not data_config_quality_open_mask(pd.DatetimeIndex([t]), session)[0]:
                continue
            # Each bucket's first 30 observations are strictly ordered; spread
            # values vary to make the selected sample set and median observable.
            spread = float(10 + selected)
            price = 1.1 if symbol_is_eur(session) else 2000.0
            digits = 5 if price < 10 else 2
            point = 10 ** -digits
            row = {"time": t, "backfill": False, "spread_avg": spread, "spread_n": 60,
                   "ask_rule": "live_avg", "point": point, "digits": digits, "bid_open": price, "bid_high": price + point * 2,
                   "bid_low": price - point, "bid_close": price + point}
            for field in ("open", "high", "low", "close"):
                row[f"ask_{field}"] = np.nan
            rows.append(row)
            selected += 1
            if selected >= 30:
                break
    return rows


def data_config_quality_open_mask(times, session):
    from fx.data.quality import open_mask
    return open_mask(pd.DatetimeIndex(times), session)


def symbol_is_eur(session):
    return session.get("daily_break") is None


def _synthetic_frame(cfg, session, *, omit_bucket=None):
    return pd.DataFrame(_synthetic_rows(cfg, session, omit_bucket=omit_bucket))


def _target_rows(cfg, symbol="EURUSD"):
    start = pd.Timestamp(cfg["gap_start_utc"])
    point, digits, bid = (0.00001, 5, 1.1) if symbol == "EURUSD" else (0.01, 2, 2000.0)
    rows = []
    for i, backfill in ((0, True), (1, False), (3 * 24 * 60, True)):
        t = start + pd.Timedelta(minutes=i)
        row = {"time": t, "backfill": backfill, "spread_avg": np.nan if backfill else 14,
               "point": point, "digits": digits, "bid_open": bid, "bid_high": bid + point * 2,
               "bid_low": bid - point, "bid_close": bid + point}
        for field in ("open", "high", "low", "close"):
            row[f"ask_{field}"] = np.nan if backfill else row[f"bid_{field}"] + point * 14
        rows.append(row)
    return pd.DataFrame(rows)


def test_profile_requires_every_open_utc_hour_bucket_for_both_symbols(cfg_pair):
    cfg, digest, sessions = cfg_pair
    frames = {symbol: _synthetic_frame(cfg, sessions[symbol]) for symbol in cfg["symbols"]}
    ready = profile_readiness(frames, config=cfg, sessions_by_symbol=sessions)
    assert ready["ready"]
    for symbol in cfg["symbols"]:
        item = ready["symbols"][symbol]
        assert item["required_bucket_count"] > 0
        assert item["covered_bucket_count"] == item["required_bucket_count"]
        for bucket in item["buckets"].values():
            assert bucket["sample_count"] == 30
            assert bucket["spread_avg_points_median"] == 24.5
            assert len(bucket["samples"]) == 30
            assert bucket["samples_first_utc"] if "samples_first_utc" in bucket else bucket["sample_first_utc"]

    missing_symbol = cfg["symbols"][0]
    missing_bucket = next(iter(required_gap_buckets(cfg, sessions[missing_symbol])))
    incomplete = dict(frames)
    incomplete[missing_symbol] = _synthetic_frame(cfg, sessions[missing_symbol], omit_bucket=missing_bucket)
    state = profile_readiness(incomplete, config=cfg, sessions_by_symbol=sessions)
    assert not state["ready"]
    assert state["symbols"][missing_symbol]["missing_buckets"] == [missing_bucket]
    with pytest.raises(ValueError, match="not complete"):
        make_frozen_profile(state, config=cfg, config_sha256=digest)


def test_only_live_unique_valid_observations_after_start_count(cfg_pair):
    cfg, _, sessions = cfg_pair
    symbol = "EURUSD"
    session = sessions[symbol]
    bucket = next(iter(required_gap_buckets(cfg, session)))
    weekday_name, hour_s = bucket.split("/")
    day, hour = WEEKDAY_INDEX[weekday_name], int(hour_s)
    t = pd.Timestamp(cfg["observations_start_utc"]).normalize()
    while t.day_of_week != day:
        t += pd.Timedelta(days=1)
    t += pd.Timedelta(hours=hour)
    rows = []
    for i in range(30):
        stamp = t + pd.Timedelta(weeks=i)
        if stamp < pd.Timestamp(cfg["observations_start_utc"]):
            continue
        rows.append({"time": stamp, "backfill": False, "spread_avg": 11.0, "spread_n": 60,
                     "ask_rule": "live_avg", "point": 1e-5, "digits": 5,
                     "source": cfg["source"], "symbol": symbol,
                     "recv_time": stamp + pd.Timedelta(seconds=30)})
    rows[4]["spread_avg"] = np.nan
    # Duplicate minute with a later receive timestamp wins but counts once.
    dup = dict(rows[0], spread_avg=999.0, recv_time=rows[0]["recv_time"] + pd.Timedelta(seconds=30))
    rows.append(dup)
    rows.extend([
        dict(rows[1], backfill=True, spread_avg=777.0),
        dict(rows[2], time=pd.Timestamp(cfg["observations_start_utc"]) - pd.Timedelta(minutes=1), spread_avg=888.0),
        dict(rows[3], time=rows[3]["time"] + pd.Timedelta(seconds=1), spread_avg=666.0),
        dict(rows[5], spread_n=0),
    ])
    profile = build_real03_gap_spread_profile(pd.DataFrame(rows), symbol, config=cfg, session=session)
    assert profile["coverage"][bucket]["unique_live_samples"] == 28
    assert profile["rejected_observations"]["invalid_spread_avg"] == 1
    assert profile["rejected_observations"]["no_measured_spread_samples"] == 1
    assert bucket in profile["missing_buckets"]


def test_point_digits_must_be_consistent_within_bucket_and_target(cfg_pair):
    cfg, digest, sessions = cfg_pair
    symbol = "EURUSD"
    session = sessions[symbol]
    frame = _synthetic_frame(cfg, session)
    key = next(iter(required_gap_buckets(cfg, session)))
    weekday_name, hour_s = key.split("/")
    weekday, hour = WEEKDAY_INDEX[weekday_name], int(hour_s)
    ix = frame.index[(frame["time"].dt.day_of_week == weekday) & (frame["time"].dt.hour == hour)][0]
    frame.loc[ix, ["point", "digits"]] = [1e-4, 4]
    profile = build_real03_gap_spread_profile(frame, symbol, config=cfg, session=session)
    assert key in profile["missing_buckets"]
    assert profile["coverage"][key]["point_unit_consistent"] is False

    all_frames = {s: _synthetic_frame(cfg, sessions[s]) for s in cfg["symbols"]}
    snapshot = make_frozen_profile(profile_readiness(all_frames, config=cfg, sessions_by_symbol=sessions),
                                   config=cfg, config_sha256=digest)
    target = _target_rows(cfg, symbol)
    target.loc[0, ["point", "digits"]] = [1e-4, 4]
    got = apply_frozen_profile(target, symbol, snapshot, config=cfg, config_sha256=digest,
                               session=session).iloc[0]
    assert got["ask_rule"] == "missing_retrospective_profile_unit_mismatch"
    assert np.isnan(got["ask_close"]) and np.isclose(got["bid_close"], 1.10001)


def test_frozen_profile_reused_after_delayed_earlier_live_observation(cfg_pair, tmp_path):
    cfg, digest, sessions = cfg_pair
    frames = {symbol: _synthetic_frame(cfg, sessions[symbol]) for symbol in cfg["symbols"]}
    ready = profile_readiness(frames, config=cfg, sessions_by_symbol=sessions)
    snapshot = make_frozen_profile(ready, config=cfg, config_sha256=digest)
    path = tmp_path / "frozen.json"
    persisted = freeze_profile(path, snapshot, config=cfg, config_sha256=digest)
    profile_hash = persisted["profile_sha256"]
    sym = "EURUSD"
    frame = _target_rows(cfg, sym)
    applied = apply_frozen_profile(frame, sym, persisted, config=cfg, config_sha256=digest,
                                   session=sessions[sym])
    assert applied.iloc[0]["ask_rule"] == PROFILE_METHOD
    stamp = pd.Timestamp(frame.iloc[0].time)
    assert applied.iloc[0]["ask_reference_bucket"] == f"{WEEKDAY_NAMES[stamp.day_of_week]}/{stamp.hour:02d}"
    assert applied.iloc[0]["ask_reference_n"] == 30
    assert applied.iloc[0]["ask_profile_sha256"] == profile_hash
    assert applied.iloc[1]["ask_rule"] == ""  # live root is untouched
    assert applied.iloc[2]["ask_rule"] == ""  # outside configured outage is untouched
    assert applied.iloc[0]["source"] == cfg["source"]

    # A delayed observation earlier than the pinned first 30 may change a fresh
    # readiness calculation, but must not replace or alter an existing release.
    delayed = frames[sym].iloc[[0]].copy()
    delayed["time"] -= pd.Timedelta(days=7 * 40)
    delayed["spread_avg"] = 999.0
    delayed["time"] = pd.Timestamp(cfg["observations_start_utc"]) + pd.Timedelta(minutes=1)
    delayed["recv_time"] = pd.Timestamp(cfg["observations_start_utc"]) + pd.Timedelta(days=100)
    frames[sym] = pd.concat([frames[sym], delayed], ignore_index=True)
    updated = profile_readiness(frames, config=cfg, sessions_by_symbol=sessions)
    candidate = make_frozen_profile(updated, config=cfg, config_sha256=digest)
    reused = freeze_profile(path, candidate, config=cfg, config_sha256=digest)
    assert reused["profile_sha256"] == profile_hash
    assert load_frozen_profile(path, config=cfg, config_sha256=digest)["profile_sha256"] == profile_hash


def test_freeze_rejects_wrong_config_and_tampered_snapshot(cfg_pair, tmp_path):
    cfg, digest, sessions = cfg_pair
    frames = {symbol: _synthetic_frame(cfg, sessions[symbol]) for symbol in cfg["symbols"]}
    profile = make_frozen_profile(profile_readiness(frames, config=cfg, sessions_by_symbol=sessions),
                                  config=cfg, config_sha256=digest)
    path = tmp_path / "profile.json"
    freeze_profile(path, profile, config=cfg, config_sha256=digest)
    with pytest.raises(ValueError, match="does not match"):
        load_frozen_profile(path, config=cfg, config_sha256="0" * 64)
    modified = json.loads(path.read_text())
    modified["profiles"][cfg["symbols"][0]].pop(next(iter(modified["profiles"][cfg["symbols"][0]])))
    path.write_text(json.dumps(modified))
    with pytest.raises(ValueError, match="hash mismatch"):
        load_frozen_profile(path, config=cfg, config_sha256=digest)

    incomplete = make_frozen_profile(profile_readiness(frames, config=cfg, sessions_by_symbol=sessions),
                                     config=cfg, config_sha256=digest)
    symbol = cfg["symbols"][0]
    incomplete["profiles"][symbol].pop(next(iter(incomplete["profiles"][symbol])))
    body = dict(incomplete)
    body.pop("profile_sha256")
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    incomplete["profile_sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
    with pytest.raises(ValueError, match="bucket coverage incomplete"):
        freeze_profile(tmp_path / "incomplete.json", incomplete, config=cfg, config_sha256=digest)


def test_freeze_link_failure_leaves_no_partial_destination_or_temp(cfg_pair, tmp_path, monkeypatch):
    cfg, digest, sessions = cfg_pair
    frames = {symbol: _synthetic_frame(cfg, sessions[symbol]) for symbol in cfg["symbols"]}
    profile = make_frozen_profile(profile_readiness(frames, config=cfg, sessions_by_symbol=sessions),
                                  config=cfg, config_sha256=digest)
    path = tmp_path / "state" / "profile.json"

    def fail_link(*args, **kwargs):
        raise OSError("simulated atomic hard-link publish failure")

    monkeypatch.setattr(hourly_spread.os, "link", fail_link)
    with pytest.raises(OSError, match="simulated atomic"):
        freeze_profile(path, profile, config=cfg, config_sha256=digest)
    assert not path.exists()
    assert list(path.parent.iterdir()) == []


def test_profile_path_is_config_hash_scoped(cfg_pair):
    _, digest, _ = cfg_pair
    assert profile_store_path(digest).name == f"{digest}.json"
    assert profile_store_path(digest).parts[-3:] == ("state", "real03-gap-spread", f"{digest}.json")
    assert ".cache" not in profile_store_path(digest).parts


def test_weekday_bucket_labels_match_utc_weekday_numbers():
    assert list(WEEKDAY_INDEX.items()) == [(name, i) for i, name in enumerate(WEEKDAY_NAMES)]
    assert WEEKDAY_INDEX["Wed"] == 2
    assert pd.Timestamp("2026-11-18T05:14Z").day_of_week == WEEKDAY_INDEX["Wed"]
