"""歷史數據頁的結論只能採用已收盤的資料及有效的完整性報告。"""
import json
import os

import pandas as pd
import pytest

from conftest import make_m1
from fx.data import quality, store
from fx.web.console import QualityJob
from fx.web.data_health import freshness

FX = {"week_open": "Sun 17:00", "week_close": "Fri 17:00"}
GOLD = {**FX, "week_open": "Sun 18:00", "daily_break": ["17:00", "18:00"]}


@pytest.mark.parametrize("session,now,last", [
    (FX, "2024-07-14 21:00:56", "2024-07-12 20:59"),
    (FX, "2024-03-10 21:00:25", "2024-03-08 21:59"),
    (GOLD, "2024-01-10 22:46:59", "2024-01-10 21:59"),
    (GOLD, "2024-07-10 21:31:59", "2024-07-10 20:59"),
    (FX, "2024-07-10 21:31:59", "2024-07-10 21:30"),
])
def test_expected_close_does_not_count_weekends_dst_breaks_or_open_bars(session, now, last):
    time = pd.Timestamp(last, tz="UTC")
    result = freshness({"M1": {"last": time.isoformat()}}, session, pd.Timestamp(now, tz="UTC"))
    assert result["state"] == "latest" and result["lag_minutes"] == 0
    assert pd.Timestamp(result["last_closed"]) == time + pd.Timedelta(minutes=1)


def test_freshness_requires_valid_files_and_checks_last_derived_bucket():
    now = pd.Timestamp("2026-12-16T14:15:10Z")
    def check(**items):
        return freshness(items, FX, now)

    assert check(M1={})["state"] == "missing"
    assert check(M1={"bad_files": 1})["state"] == "unreadable"
    assert check(M1={"last": "2026-12-16T14:15:00Z"})["state"] == "invalid"
    assert check(M1={"last": "2026-12-03T14:14:00Z"})["lag_minutes"] == 13 * 1440
    m1 = {"last": "2026-12-16T14:14:00Z"}
    result = check(M1=m1, H1={"last": "2026-12-16T13:00:00Z"}, M5={})
    assert result["state"] == "incomplete" and result["pending_timeframes"] == ["H1", "M5"]
    assert check(M1=m1, H1={"last": "2026-12-16T14:00:00Z"}, D1={"last": "2026-12-15T22:00:00Z"})["state"] == "latest"
    assert freshness({"M1": m1}, {}, now)["state"] == "unknown"


def test_quality_ranges_share_threshold_and_exclude_closed_minutes():
    times = pd.Series(pd.to_datetime(["2024-01-10 21:59", "2024-01-10 23:30", "2024-01-11 00:02"], utc=True))
    issues = []
    assert quality.count_gaps(times, GOLD, 30, issues=issues) == (1, 31)
    assert issues == [{"kind": "gap", "start": "2024-01-10T23:31:00+00:00", "end": "2024-01-11T00:01:00+00:00"}]
    issues.clear()
    weekend = pd.Series(pd.to_datetime(["2024-07-12 20:59", "2024-07-14 21:00"], utc=True))
    assert quality.count_gaps(weekend, FX, 30, issues=issues) == (0, 0)
    assert not issues


def test_quality_includes_cross_year_and_merged_errors_without_prices(tmp_path):
    spec = {"EURUSD": {"session": FX, "pip_size": 0.0001}}
    data = make_m1(pd.to_datetime(["2024-12-31 23:43", "2025-01-01 00:15",
                                  "2025-01-01 00:16", "2025-01-01 00:17"], utc=True))
    data.loc[1, "bid_high"] = data.loc[1, "bid_low"] - .01
    data.loc[2, "ask_close"] = data.loc[2, "bid_close"] - .01
    store.merge_write(tmp_path, "EURUSD", data)
    path = store.m1_dir(tmp_path, "EURUSD") / "2025.parquet"
    year = pd.read_parquet(path)
    pd.concat([year, year.iloc[[2]]], ignore_index=True).to_parquet(path)
    job = QualityJob(tmp_path, spec, {}, 30, tmp_path / "report.json")
    job.trigger()
    job.wait(10)
    status = job.status()
    assert status["state"] == "idle" and not status["stale"]
    issues = status["result"]["symbols"]["EURUSD"]["issues"]
    assert issues == [
        {"kind": "time", "start": "2025-01-01T00:17:00+00:00", "end": "2025-01-01T00:17:00+00:00"},
        {"kind": "price", "start": "2025-01-01T00:15:00+00:00", "end": "2025-01-01T00:16:00+00:00"},
        {"kind": "gap", "start": "2024-12-31T23:44:00+00:00", "end": "2025-01-01T00:14:00+00:00"},
    ]
    job.gap_minutes += 1
    assert job.status()["stale"]
    job.gap_minutes -= 1
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1000))
    assert job.status()["stale"]
    job.cache_file.write_text(json.dumps({"symbols": {}}))
    assert job.status()["stale"]


def test_missing_or_infinite_prices_are_errors_and_each_bar_counts_once():
    df = make_m1(pd.date_range("2025-01-08", periods=4, freq="min", tz="UTC"))
    df.loc[0, "bid_low"] = float("nan")
    df.loc[1, "ask_high"] = float("inf")
    df.loc[2, "ask_close"] = df.loc[2, "bid_close"] - 0.01
    df.loc[2, "bid_high"] = df.loc[2, "bid_low"] - 0.01
    issues = []
    stats = quality.year_stats(df, {"session": FX, "pip_size": .0001}, 30, issues=issues)
    assert stats["anomaly_rows"] == 3
    assert issues == [{"kind": "price", "start": "2025-01-08T00:00:00+00:00", "end": "2025-01-08T00:02:00+00:00"}]


@pytest.mark.parametrize("stamp", ["bad-timestamp", None])
def test_broken_timestamps_only_mark_the_affected_file(tmp_path, stamp):
    from fx.web.console import DataInventory

    store.merge_write(tmp_path, "EURUSD", make_m1(pd.date_range("2025-01-08", periods=3, freq="min", tz="UTC")))
    path = store.m1_dir(tmp_path, "XAUUSD") / "2025.parquet"
    path.parent.mkdir(parents=True)
    pd.DataFrame({"time": [stamp]}).to_parquet(path)
    inv = DataInventory(tmp_path, {"EURUSD": {}, "XAUUSD": {}}, {}).summary()
    assert inv["EURUSD"]["M1"]["rows"] == 3
    assert inv["XAUUSD"]["M1"]["bad_files"] == 1
