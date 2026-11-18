"""Prior-session spread estimates never borrow current quote state or cross market breaks."""
from __future__ import annotations

import numpy as np
import pandas as pd
import hashlib

from fx.bridge.spread import reconstruct_backfill_asks
from fx.bridge.livestore import LiveStore
from fx.data import config

SESSION = config.symbol("EURUSD")["session"]
XAU_SESSION = config.symbol("XAUUSD")["session"]


def _row(at, *, backfill, spread=np.nan, source="src-a", symbol="EURUSD", price=1.1, ask_rule="legacy"):
    bid = {f"bid_{field}": price + shift for field, shift in
           (("open", 0), ("high", .0002), ("low", -.0001), ("close", .0001))}
    ask = {f"ask_{field.removeprefix('bid_')}": value + .001 for field, value in bid.items()}
    return {"time": pd.Timestamp(at), **bid, **ask, "source": source, "symbol": symbol,
            "backfill": backfill, "spread_avg": spread, "point": .00001, "digits": 5,
            "ask_spread_pts": 100.0, "ask_rule": ask_rule}


def _minute_rows(day, *, spread, lo=0, hi=11, source="src-a", symbol="EURUSD"):
    return [_row(pd.Timestamp(day, tz="UTC") + pd.Timedelta(minutes=i), backfill=False, spread=spread,
                 source=source, symbol=symbol) for i in range(lo, hi)]


def test_sunday_2200_open_uses_prior_sunday_profile_not_weekday_break_or_current_session():
    rows = []
    rows += _minute_rows("2026-11-01 22:00", spread=20)  # prior Sunday open
    rows += _minute_rows("2026-11-08 22:00", spread=40)  # prior Sunday open
    rows += _minute_rows("2026-11-09 22:00", spread=900) # weekday 17:00 NY daily break
    rows += _minute_rows("2026-11-15 22:00", spread=800) # same session must not leak forward
    target = _row("2026-11-15 22:02", backfill=True, price=1.23456)
    rows.append(target)
    result = reconstruct_backfill_asks(pd.DataFrame(rows), SESSION)
    got = result.iloc[-1]
    assert got.ask_rule == "fill_previous_sessions_median"
    assert got.ask_spread_pts == 30
    assert got.ask_reference_n == 16 and got.ask_reference_sessions == 2
    assert got.ask_close == round(got.bid_close + 30 * got.point, got.digits)
    assert all(got[f"ask_{field}"] == round(got[f"bid_{field}"] + 30 * got.point, got.digits)
               for field in ("open", "high", "low", "close"))


def test_weekday_2200_break_samples_cannot_estimate_other_session_minute():
    rows = []
    # 22:03 UTC on these Mondays is 17:03 New York, during the daily break.
    for day in ("2026-11-02", "2026-11-03", "2026-11-04"):
        rows += _minute_rows(f"{day} 22:00", spread=999)
    # A prior Sunday opening at the same session-relative minute is usable.
    rows += _minute_rows("2026-11-01 22:00", spread=16)
    target = _row("2026-11-08 22:03", backfill=True)
    rows.append(target)
    result = reconstruct_backfill_asks(pd.DataFrame(rows), SESSION)
    got = result.iloc[-1]
    # Only one prior session is represented, so cold start remains explicit.
    assert got.ask_rule == "missing_prior_session_spread"
    assert got.ask_reference_sessions == 1
    assert np.isnan(got.ask_spread_pts) and np.isnan(got.ask_close)


def test_insufficient_history_preserves_bid_and_missing_ask_marker():
    rows = _minute_rows("2026-11-01 22:00", spread=12)
    target = _row("2026-11-08 22:02", backfill=True, price=1.26789, ask_rule="fill_spread_now")
    rows.append(target)
    original = pd.DataFrame(rows)
    before = original.copy(deep=True)
    result = reconstruct_backfill_asks(original, SESSION)
    got = result.iloc[-1]
    assert original.equals(before)  # canonical calculation is a pure view
    assert got.ask_rule == "missing_prior_session_spread"
    assert got.bid_open == target["bid_open"] and got.bid_close == target["bid_close"]
    assert all(np.isnan(got[f"ask_{field}"]) for field in ("open", "high", "low", "close"))
    assert np.isnan(got.ask_spread_pts) and got.ask_reference_sessions == 1


def test_estimator_never_mixes_sources_or_symbols():
    rows = []
    for day, spread in (("2026-11-01", 10), ("2026-11-08", 14)):
        rows += _minute_rows(f"{day} 22:00", spread=spread, source="src-a")
        rows += _minute_rows(f"{day} 22:00", spread=1000, source="src-b")
        rows += _minute_rows(f"{day} 22:00", spread=2000, source="src-a", symbol="XAUUSD")
    rows.append(_row("2026-11-15 22:02", backfill=True, source="src-a", symbol="EURUSD"))
    got = reconstruct_backfill_asks(pd.DataFrame(rows), SESSION).iloc[-1]
    assert got.ask_spread_pts == 12
    assert got.ask_reference_sessions == 2


def test_live_rows_are_left_as_observed():
    frame = pd.DataFrame([_row("2026-11-15 22:02", backfill=False, spread=13, ask_rule="live_avg")])
    result = reconstruct_backfill_asks(frame, SESSION)
    assert result.iloc[0].ask_rule == "live_avg"
    assert result.iloc[0].ask_spread_pts == frame.iloc[0].ask_spread_pts


def test_rollover_boundary_profile_stays_wide_in_winter_and_summer():
    cases = [
        ("2026-11-10 22:02", "22:00", ["2026-11-03", "2026-11-04", "2026-11-05"], 120.0),
        ("2026-06-10 21:02", "21:00", ["2026-06-03", "2026-06-04", "2026-06-05"], 180.0),
    ]
    for target_time, boundary, previous_days, wide_spread in cases:
        rows = []
        hour, minute = (int(x) for x in boundary.split(":"))
        boundary_minute = hour * 60 + minute
        before_hour, before_minute = divmod(boundary_minute - 6, 60)
        for day in previous_days:
            # Ordinary pre-boundary observations are six minutes earlier in
            # the trading day; they must not dilute the rollover profile.
            rows += _minute_rows(f"{day} {before_hour:02}:{before_minute:02}", spread=12, hi=6)
            rows += _minute_rows(f"{day} {boundary}", spread=wide_spread, hi=8)
        rows.append(_row(target_time, backfill=True))
        frame = pd.DataFrame(rows)
        frame["time"] = pd.to_datetime(frame["time"], utc=True).dt.as_unit("us")
        got = reconstruct_backfill_asks(frame, SESSION).iloc[-1]
        assert got.ask_rule == "fill_previous_sessions_median"
        assert got.ask_spread_pts == wide_spread
        assert got.ask_reference_sessions >= 2


def test_xau_configured_daily_break_is_excluded_in_both_dst_seasons():
    for target, boundary, history_days in (
        ("2026-11-10 22:02", "22:00", ("2026-11-03", "2026-11-04", "2026-11-05")),
        ("2026-06-10 21:02", "21:00", ("2026-06-03", "2026-06-04", "2026-06-05")),
    ):
        rows = []
        for day in history_days:
            rows += _minute_rows(f"{day} {boundary}", spread=300, symbol="XAUUSD")
        rows.append(_row(target, backfill=True, symbol="XAUUSD"))
        got = reconstruct_backfill_asks(pd.DataFrame(rows), XAU_SESSION).iloc[-1]
        assert got.ask_rule == "missing_prior_session_spread"
        assert got.ask_reference_n == 0
        assert np.isnan(got.ask_spread_pts)


def test_xau_backfill_target_inside_daily_break_never_gets_a_quote():
    rows = []
    # XAU 17:02 New York is open and has enough history at relative minute 2.
    for day in ("2026-11-03", "2026-11-04"):
        rows += _minute_rows(f"{day} 22:02", spread=25, symbol="XAUUSD")
    # XAU is closed from 17:00–18:00 New York; the target is 17:02.
    rows.append(_row("2026-11-10 22:02", backfill=True, symbol="XAUUSD"))
    got = reconstruct_backfill_asks(pd.DataFrame(rows), XAU_SESSION).iloc[-1]
    assert got.ask_rule == "missing_prior_session_spread"
    assert got.ask_reference_n == 0 and got.ask_reference_sessions == 0
    assert np.isnan(got.ask_close) and got.bid_close == 1.1001


def test_duplicate_live_timestamp_counts_once_and_last_observation_wins():
    rows = []
    for day, spread in (("2026-11-01", 20), ("2026-11-08", 40)):
        rows += _minute_rows(f"{day} 22:00", spread=spread)
    duplicate = _row("2026-11-01 22:00", backfill=False, spread=1000)
    rows.insert(0, duplicate)
    rows.append(_row("2026-11-15 22:02", backfill=True))
    got = reconstruct_backfill_asks(pd.DataFrame(rows), SESSION).iloc[-1]
    assert got.ask_reference_sessions == 2
    assert got.ask_reference_n == 16
    assert got.ask_spread_pts == 30


def test_canonical_read_rebuilds_legacy_backfill_without_rewriting_parquet(tmp_path):
    store = LiveStore(tmp_path / "live")
    rows = []
    rows += _minute_rows("2026-11-01 22:00", spread=20)
    rows += _minute_rows("2026-11-08 22:00", spread=40)
    legacy = _row("2026-11-15 22:02", backfill=True, ask_rule="fill_spread_now")
    rows.append(legacy)
    frame = pd.DataFrame(rows)
    frame["recv_time"] = pd.Timestamp("2026-11-16 00:00Z")
    store.write("src-a", "EURUSD", frame)
    shard = tmp_path / "live/src-a/EURUSD/m1/day/2026-11-15.parquet"
    before = hashlib.sha256(shard.read_bytes()).hexdigest()

    raw = store.read("src-a", "EURUSD")
    old = raw.loc[raw["backfill"]].iloc[0]
    canonical = store.read_canonical(
        "src-a", "EURUSD", SESSION,
        start=pd.Timestamp("2026-11-15 22:02Z"),
        end=pd.Timestamp("2026-11-15 22:03Z"),
    )
    after = hashlib.sha256(shard.read_bytes()).hexdigest()
    assert old["ask_rule"] == "fill_spread_now"  # raw history remains auditable
    assert len(canonical) == 1
    assert canonical.iloc[0]["ask_rule"] == "fill_previous_sessions_median"
    assert canonical.iloc[0]["ask_spread_pts"] == 30
    assert canonical.iloc[0]["bid_close"] == old["bid_close"]
    assert before == after
