import pytest
import pandas as pd

from fx.shadow.feed import ContinuousLiveStore, route_pauses
from fx.shadow.runner import _admit
from fx.data import config


PRIMARY = "fxcm-usddemo02"
DONOR = "fxcm-usdreal03"
SYMBOL = "XAUUSD"
CUTOVER = pd.Timestamp("2026-11-17T06:45:00Z")
ROUTES = {SYMBOL: {"mode": "merged", "enabled": True, "primary": PRIMARY,
                   "fallback": {"source": DONOR, "start_utc_inclusive": CUTOVER.isoformat()},
                   "only_local": True},
          "EURUSD": {"mode": "paused", "enabled": False, "primary": PRIMARY,
                     "fallback": {"source": DONOR, "start_utc_inclusive": CUTOVER.isoformat()},
                     "only_local": True}}



@pytest.fixture(autouse=True)
def _isolated_gap_profile_store(tmp_path, monkeypatch):
    """不讀真倉 data/state 裡已凍結的斷檔點差 profile（11-22 起真的存在了）。"""
    from fx.bridge import hourly_spread
    monkeypatch.setattr(hourly_spread, "PROFILE_STORE", tmp_path / "gap-profile-store")

def frame(times, source_value, *, invalid=()):
    rows = []
    for t in times:
        v = float(source_value)
        row = {"time": t, "ticks": 1, "spread_close": 0.3, "spread_max": 0.5,
               "spread_avg": 0.3, "spread_n": 1, "backfill": False,
               "ask_rule": f"rule-{source_value}", "ask_spread_pts": 30.0,
               "ask_reference_n": 20, "ask_reference_sessions": 4,
               "point": 0.01, "digits": 2,
               "recv_time": t + pd.Timedelta(minutes=1), "offset_s": 0,
               "offset_from": "test", "time_server": 1}
        for side in ("bid", "ask"):
            for field in ("open", "high", "low", "close"):
                row[f"{side}_{field}"] = v + (0.1 if side == "ask" else 0.0)
        if t in invalid:
            row["ask_close"] = float("nan")
            row["ask_rule"] = "missing_prior_session_spread"
        rows.append(row)
    return pd.DataFrame(rows)


class FakeCanonicalStore:
    def __init__(self, values):
        self.values = values
        self.calls = []

    def read(self, source, symbol, start=None, end=None):
        self.calls.append(("raw", source, symbol))
        return self.values.get((source, symbol), pd.DataFrame()).copy()

    def read_canonical(self, source, symbol, session, start=None, end=None):
        self.calls.append(("canonical", source, symbol))
        result = self.values.get((source, symbol), pd.DataFrame()).copy()
        if start is not None:
            result = result.loc[result.time >= start]
        if end is not None:
            result = result.loc[result.time < end]
        return result.reset_index(drop=True)


def test_merge_uses_whole_bar_fills_gaps_and_primary_wins_ties_without_mutation():
    t0, t1, t2, t3 = (CUTOVER - pd.Timedelta(minutes=1), CUTOVER,
                      CUTOVER + pd.Timedelta(minutes=1), CUTOVER + pd.Timedelta(minutes=2))
    primary = frame([t0, t1], 2000.0)
    donor = frame([t0, t1, t2, t3], 2100.0, invalid=[t3])
    primary_before, donor_before = primary.copy(deep=True), donor.copy(deep=True)
    raw = FakeCanonicalStore({(PRIMARY, SYMBOL): primary, (DONOR, SYMBOL): donor})
    feed = ContinuousLiveStore(raw, {SYMBOL: {"session": {}}}, ROUTES)

    got = feed.read(PRIMARY, SYMBOL, start=t0, end=t3 + pd.Timedelta(minutes=1))

    assert list(got.time) == [t0, t1, t2, t3]  # preserve invalid source evidence for blocking
    assert list(got.source) == [PRIMARY, DONOR, DONOR, DONOR]
    assert list(got.bid_open) == [2000.0, 2100.0, 2100.0, 2100.0]
    assert list(got.ask_open) == [2000.1, 2100.1, 2100.1, 2100.1]  # no bid/ask cross-source splice
    assert got.loc[2, "ask_rule"] == "rule-2100.0"
    assert got.loc[2, "ask_reference_sessions"] == 4
    assert got.loc[3, "ask_rule"] == "missing_prior_session_spread"
    assert pd.isna(got.loc[3, "ask_close"])
    pd.testing.assert_frame_equal(primary, primary_before)
    pd.testing.assert_frame_equal(donor, donor_before)


def test_fallback_is_clamped_to_cutover_and_disabled_symbol_uses_original_source():
    t0 = CUTOVER - pd.Timedelta(minutes=1)
    primary = frame([t0], 2000.0).iloc[0:0].copy()
    donor = frame([t0, CUTOVER], 2100.0)
    raw = FakeCanonicalStore({(PRIMARY, SYMBOL): primary, (DONOR, SYMBOL): donor,
                              (PRIMARY, "EURUSD"): frame([t0], 1.0)})
    feed = ContinuousLiveStore(raw, {SYMBOL: {"session": {}}, "EURUSD": {"session": {}}}, ROUTES)

    gold = feed.read(PRIMARY, SYMBOL, start=t0, end=CUTOVER + pd.Timedelta(minutes=1))
    eur = feed.read(PRIMARY, "EURUSD", start=t0, end=CUTOVER)

    assert list(gold.time) == [CUTOVER]
    assert list(gold.source) == [DONOR]
    assert raw.calls[-1][0] == "raw"
    assert route_pauses(ROUTES["EURUSD"]) is True


def test_demo_backfill_cannot_mask_fixed_real03_gap_input_or_fill_its_missing_minutes(monkeypatch):
    gap_start = pd.Timestamp("2026-11-17T06:45:00Z")
    gap_end = pd.Timestamp("2026-11-18T05:14:00Z")
    blocked = gap_start + pd.Timedelta(minutes=1)
    primary_only = gap_start + pd.Timedelta(minutes=2)
    primary = frame([gap_start, blocked, primary_only, gap_end], 2000.0)
    # Simulate Demo02 later recovering its historical bars. The Real03 row
    # with a missing ask remains blocking evidence; it must not be masked.
    primary["backfill"] = True
    donor = frame([gap_start, blocked, gap_end], 2100.0, invalid=[blocked])
    donor["backfill"] = True
    raw = FakeCanonicalStore({(PRIMARY, SYMBOL): primary, (DONOR, SYMBOL): donor})
    feed = ContinuousLiveStore(raw, {SYMBOL: {"session": {}}}, ROUTES)
    monkeypatch.setattr(feed, "_apply_gap_profile", lambda rows, _symbol: rows)

    got = feed.read(PRIMARY, SYMBOL, start=gap_start, end=gap_end + pd.Timedelta(minutes=1))

    assert list(got.time) == [gap_start, blocked, gap_end]
    assert list(got.source) == [DONOR, DONOR, PRIMARY]
    assert got.loc[0, "bid_open"] == 2100.0
    assert got.loc[1, "ask_rule"] == "missing_prior_session_spread"
    assert pd.isna(got.loc[1, "ask_close"])
    # The fixed Real03 window ends exclusively; ordinary primary precedence
    # resumes immediately afterwards.
    assert got.loc[2, "bid_open"] == 2000.0


def test_bounded_legacy_snapshot_keeps_only_old_backfill_asks_and_records_provenance():
    times = [CUTOVER + pd.Timedelta(minutes=i) for i in range(5)]
    raw_donor = frame(times, 2100.0)
    raw_donor.loc[0, "backfill"] = True
    raw_donor.loc[0, "ask_rule"] = "fill_recent_median"
    raw_donor.loc[0, "recv_time"] = CUTOVER + pd.Timedelta(hours=1)
    raw_donor.loc[0, "ask_spread_pts"] = 10.0
    raw_donor.loc[0, "ask_reference_n"] = 20
    raw_donor.loc[0, "ask_reference_sessions"] = 4
    raw_donor.loc[1, "backfill"] = True
    raw_donor.loc[1, "ask_rule"] = "fill_spread_now"
    raw_donor.loc[1, "recv_time"] = CUTOVER + pd.Timedelta(hours=2)
    raw_donor.loc[1, "ask_spread_pts"] = 10.0
    raw_donor.loc[1, ["ask_reference_n", "ask_reference_sessions"]] = 0
    raw_donor.loc[2, "backfill"] = False
    raw_donor.loc[3, "backfill"] = True
    raw_donor.loc[3, "ask_rule"] = "fill_spread_now"
    raw_donor.loc[3, "recv_time"] = CUTOVER + pd.Timedelta(hours=1)
    raw_donor.loc[3, "ask_spread_pts"] = 10.0
    raw_donor.loc[3, ["ask_reference_n", "ask_reference_sessions"]] = 0
    raw_donor.loc[4, "backfill"] = True
    raw_donor.loc[4, "ask_rule"] = "fill_spread_now"
    raw_donor.loc[4, "recv_time"] = CUTOVER + pd.Timedelta(hours=1)
    raw_donor.loc[4, "ask_spread_pts"] = 10.0
    raw_donor.loc[4, ["ask_reference_n", "ask_reference_sessions"]] = 0
    raw_donor.loc[4, "ask_close"] = raw_donor.loc[4, "bid_close"] + 0.2  # conflicts with 10 pts
    canonical = raw_donor.copy(deep=True)
    canonical.loc[[0, 1, 2, 4], [f"ask_{part}" for part in ("open", "high", "low", "close")]] = float("nan")
    canonical.loc[[0, 1, 2, 4], "ask_rule"] = "missing_prior_session_spread"
    canonical.loc[[0, 1, 2, 4], "ask_spread_pts"] = float("nan")
    canonical.loc[[0, 1, 2, 4], "ask_reference_n"] = 0
    canonical.loc[[0, 1, 2, 4], "ask_reference_sessions"] = 0
    # A complete canonical estimate must win over the valid old persisted ask.
    for field in ("open", "high", "low", "close"):
        canonical.loc[3, f"ask_{field}"] = round(canonical.loc[3, f"bid_{field}"] + 0.2, 2)
    canonical.loc[3, "ask_rule"] = "fill_previous_sessions_median"
    canonical.loc[3, "ask_spread_pts"] = 20.0
    canonical.loc[3, "ask_reference_n"] = 16
    canonical.loc[3, "ask_reference_sessions"] = 2
    route = {**ROUTES[SYMBOL], "legacy_snapshot": {
        "enabled": True,
        "recv_time_exclusive_before": (CUTOVER + pd.Timedelta(hours=2)).isoformat(),
        "accepted_original_ask_rules": ["fill_spread_now", "fill_recent_median"],
        "provenance": "legacy_cutover_snapshot",
    }}
    routes = {SYMBOL: route}
    store = FakeCanonicalStore({(PRIMARY, SYMBOL): frame([], 2000.0), (DONOR, SYMBOL): canonical})
    store.values[(DONOR, SYMBOL)] = raw_donor
    store.values[('canonical', DONOR, SYMBOL)] = canonical
    store.read_canonical = lambda source, symbol, session, start=None, end=None: (
        store.values.get(('canonical', source, symbol), store.values.get((source, symbol), pd.DataFrame())).copy())
    feed = ContinuousLiveStore(store, {SYMBOL: {"session": {}}}, routes)

    got = feed.read(PRIMARY, SYMBOL, start=CUTOVER, end=times[-1] + pd.Timedelta(minutes=1))

    assert got.loc[0, "ask_close"] == raw_donor.loc[0, "ask_close"]
    assert got.loc[0, "ask_rule"] == "fill_recent_median"
    assert got.loc[0, "ask_provenance"] == "legacy_cutover_snapshot"
    assert got.loc[0, "ask_spread_pts"] == 10.0
    assert got.loc[0, "ask_reference_n"] == 20 and got.loc[0, "ask_reference_sessions"] == 4
    assert got.loc[1, "ask_rule"] == "missing_prior_session_spread"  # exclusive bound
    assert pd.isna(got.loc[1, "ask_close"])
    assert got.loc[2, "ask_rule"] == "missing_prior_session_spread"  # live rows never qualify
    assert pd.isna(got.loc[2, "ask_close"])
    assert got.loc[3, "ask_close"] == canonical.loc[3, "ask_close"]
    assert got.loc[3, "ask_rule"] == "fill_previous_sessions_median"
    assert got.loc[3, "ask_spread_pts"] == 20.0
    assert got.loc[3, "ask_reference_n"] == 16 and got.loc[3, "ask_reference_sessions"] == 2
    assert got.loc[4, "ask_rule"] == "missing_prior_session_spread"  # inconsistent old method is rejected
    assert pd.isna(got.loc[4, "ask_close"])
    pd.testing.assert_frame_equal(canonical, store.values[('canonical', DONOR, SYMBOL)])


def test_bar_with_missing_ask_remains_a_gap_even_if_broker_empty_ranges_cover_it():
    start = pd.Timestamp("2026-11-18T07:00:00Z")
    blocked = start + pd.Timedelta(minutes=1)
    market = frame([start, start + pd.Timedelta(minutes=2)], 2100.0)
    session = config.symbol("XAUUSD")["session"]
    covered_range = [(int(start.timestamp()), int((start + pd.Timedelta(minutes=4)).timestamp()))]

    eligible, gap, skipped = _admit(market, start, session, confirmed=lambda: covered_range,
                                    blocked=[blocked])

    assert list(eligible.time) == [start]
    assert gap == blocked
    assert skipped == []


def test_all_unusable_bars_and_trailing_unusable_bars_still_report_first_gap_in_ns():
    start = pd.Timestamp("2026-11-18T07:00:00Z").as_unit("us")
    session = config.symbol("XAUUSD")["session"]
    empty = frame([], 2100.0)
    invalid_times = [start + pd.Timedelta(minutes=1), start + pd.Timedelta(minutes=2)]
    eligible, gap, skipped = _admit(empty, start, session, blocked=invalid_times)
    assert eligible.empty
    assert gap == start.as_unit("ns")  # earliest unconfirmed minute precedes the first unusable row
    assert skipped == []

    valid = frame([start], 2100.0)
    invalid_tail = [start + pd.Timedelta(minutes=1), start + pd.Timedelta(minutes=2)]
    eligible, gap, skipped = _admit(valid, start, session, blocked=invalid_tail)
    assert list(eligible.time) == [start]
    assert gap == invalid_tail[0].as_unit("ns")
    assert skipped == []


def test_cutover_adjacent_empty_certificates_keep_separate_authority_ranges():
    start = pd.Timestamp("2026-11-18T07:00:00Z")
    session = config.symbol("XAUUSD")["session"]
    market = frame([start + pd.Timedelta(minutes=3)], 2100.0)
    a, cutover, b = (int((start + pd.Timedelta(minutes=k)).timestamp()) for k in (0, 2, 3))
    eligible, gap, skipped = _admit(
        market, start, session, confirmed=lambda: [(a, cutover), (cutover, b)],
        preserve_range_boundaries=True)

    assert gap is None
    assert list(eligible.time) == [start + pd.Timedelta(minutes=3)]
    assert [(row["minutes"], row["confirmed"]) for row in skipped] == [
        (2, [pd.Timestamp(a, unit="s", tz="UTC").isoformat(),
             pd.Timestamp(cutover, unit="s", tz="UTC").isoformat()]),
        (1, [pd.Timestamp(cutover, unit="s", tz="UTC").isoformat(),
             pd.Timestamp(b, unit="s", tz="UTC").isoformat()]),
    ]
