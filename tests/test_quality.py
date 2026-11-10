import pandas as pd

from fx.data import quality

from conftest import make_m1

FX = {"week_open": "Sun 17:00", "week_close": "Fri 17:00", "daily_break": None}
GOLD = {"week_open": "Sun 18:00", "week_close": "Fri 17:00", "daily_break": ["17:00", "18:00"]}


def _minutes(start, end):
    return pd.Series(pd.date_range(start, end, freq="1min", tz="UTC"))


def test_weekend_is_not_a_gap():
    # 夏令時：週五 21:00 UTC 收市，週日 21:00 UTC 開市
    t = pd.concat([_minutes("2024-07-12 18:00", "2024-07-12 20:59"),
                   _minutes("2024-07-14 21:00", "2024-07-14 23:00")])
    assert quality.count_gaps(t, FX, 30) == (0, 0)


def test_gap_inside_session_counted():
    t = pd.concat([_minutes("2024-07-10 10:00", "2024-07-10 10:59"),
                   _minutes("2024-07-10 11:31", "2024-07-10 12:00"),   # 缺 31 分
                   _minutes("2024-07-10 12:21", "2024-07-10 13:00")])  # 缺 20 分
    assert quality.count_gaps(t, FX, 30) == (1, 31)
    assert quality.count_gaps(t, FX, 15) == (2, 31)


def test_gold_daily_break_excluded():
    # 冬令時：紐約 17:00–18:00 = UTC 22:00–23:00
    t = pd.concat([_minutes("2024-01-10 21:00", "2024-01-10 21:59"),
                   _minutes("2024-01-10 23:00", "2024-01-10 23:30")])
    assert quality.count_gaps(t, GOLD, 30) == (0, 0)
    assert quality.count_gaps(t, FX, 30) == (1, 60)


def test_year_stats_counts():
    df = make_m1(pd.date_range("2024-07-10 10:00", periods=5, freq="1min", tz="UTC"), spread=0.0002)
    df.loc[1, "bid_high"] = df.loc[1, "bid_low"] - 0.001        # high < low
    df.loc[2, "ask_close"] = df.loc[2, "bid_close"] - 0.0001     # ask < bid
    df = pd.concat([df, df.iloc[[3]]], ignore_index=True)        # 重複且非遞增
    spec = {"pip_size": 0.0001, "session": FX}
    s = quality.year_stats(df, spec, 30)
    assert s["rows"] == 6
    assert s["duplicates"] == 1 and s["non_increasing"] == 1
    assert s["high_lt_low"] == 1 and s["ask_lt_bid"] == 1
    assert s["spread_median_pips"] == 2.0
