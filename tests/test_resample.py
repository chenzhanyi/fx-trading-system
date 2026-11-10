import numpy as np
import pandas as pd
import pytest

from fx.data.resample import TIMEFRAMES, resample

from conftest import make_m1

U = lambda s: pd.Timestamp(s, tz="UTC")  # noqa: E731


def _bars(times):
    return make_m1(times)


# ---------- 合成正確性（手算） ----------

def test_m5_hand_computed():
    rows = [  # time, bid o h l c, ask o h l c, volume
        ("2024-07-10 10:00", 1.0, 1.5, 0.9, 1.2, 1.1, 1.6, 1.0, 1.3, 2.0),
        ("2024-07-10 10:01", 1.2, 1.8, 1.1, 1.7, 1.3, 1.9, 1.2, 1.8, 3.0),
        ("2024-07-10 10:04", 1.7, 1.7, 0.5, 0.6, 1.8, 1.8, 0.6, 0.7, 1.5),
        ("2024-07-10 10:05", 0.6, 0.9, 0.6, 0.8, 0.7, 1.0, 0.7, 0.9, 4.0),
    ]
    cols = ["time", "bid_open", "bid_high", "bid_low", "bid_close",
            "ask_open", "ask_high", "ask_low", "ask_close", "volume"]
    m1 = pd.DataFrame(rows, columns=cols)
    m1["time"] = pd.to_datetime(m1["time"], utc=True)
    m1["source"] = ["archive", "archive", "oanda", "oanda"]
    out = resample(m1, "M5")
    assert list(out["open_time"]) == [U("2024-07-10 10:00"), U("2024-07-10 10:05")]
    assert list(out["close_time"]) == [U("2024-07-10 10:05"), U("2024-07-10 10:10")]
    a = out.iloc[0]
    assert (a.bid_open, a.bid_high, a.bid_low, a.bid_close) == (1.0, 1.8, 0.5, 0.6)
    assert (a.ask_open, a.ask_high, a.ask_low, a.ask_close) == (1.1, 1.9, 0.6, 0.7)
    assert a.volume == 6.5
    assert a.source == "mixed"
    b = out.iloc[1]
    assert (b.bid_open, b.bid_high, b.bid_low, b.bid_close, b.volume) == (0.6, 0.9, 0.6, 0.8, 4.0)
    assert b.source == "oanda"


def test_unsorted_input_same_result():
    m1 = _bars(pd.date_range("2024-07-10 10:00", periods=30, freq="1min", tz="UTC"))
    shuffled = m1.sample(frac=1, random_state=1)
    for tf in ("M15", "H1"):
        pd.testing.assert_frame_equal(resample(m1, tf), resample(shuffled, tf))


def test_utc_alignment_m15_h1():
    m1 = _bars([U("2024-07-10 10:14"), U("2024-07-10 10:15"), U("2024-07-10 10:59"), U("2024-07-10 11:00")])
    m15 = resample(m1, "M15")
    assert list(m15["open_time"]) == [U("2024-07-10 10:00"), U("2024-07-10 10:15"),
                                      U("2024-07-10 10:45"), U("2024-07-10 11:00")]
    h1 = resample(m1, "H1")
    assert list(h1["open_time"]) == [U("2024-07-10 10:00"), U("2024-07-10 11:00")]
    assert list(h1["close_time"]) == [U("2024-07-10 11:00"), U("2024-07-10 12:00")]


def test_unknown_timeframe():
    with pytest.raises(ValueError):
        resample(_bars([U("2024-07-10 10:00")]), "H2")


# ---------- H4 / D1 紐約 17:00 日界 ----------

def _bounds(tf, t):
    out = resample(_bars([U(t)]), tf)
    return out["open_time"].iloc[0], out["close_time"].iloc[0]


@pytest.mark.parametrize("t, d1_open, d1_close", [
    # 夏令時（EDT, UTC-4）：紐約 17:00 = UTC 21:00
    ("2024-07-10 20:59", "2024-07-09 21:00", "2024-07-10 21:00"),
    ("2024-07-10 21:00", "2024-07-10 21:00", "2024-07-11 21:00"),
    # 冬令時（EST, UTC-5）：紐約 17:00 = UTC 22:00
    ("2024-01-10 21:59", "2024-01-09 22:00", "2024-01-10 22:00"),
    ("2024-01-10 22:00", "2024-01-10 22:00", "2024-01-11 22:00"),
])
def test_d1_ny_boundary(t, d1_open, d1_close):
    assert _bounds("D1", t) == (U(d1_open), U(d1_close))


@pytest.mark.parametrize("t, h4_open", [
    ("2024-07-10 21:00", "2024-07-10 21:00"),   # 夏：紐約 17、21、1、5、9、13 點 = UTC 21、1、5、9、13、17
    ("2024-07-11 00:59", "2024-07-10 21:00"),
    ("2024-07-11 01:00", "2024-07-11 01:00"),
    ("2024-07-11 16:59", "2024-07-11 13:00"),
    ("2024-07-11 17:00", "2024-07-11 17:00"),
    ("2024-01-10 22:00", "2024-01-10 22:00"),   # 冬：UTC 22、2、6、10、14、18
    ("2024-01-11 01:59", "2024-01-10 22:00"),
    ("2024-01-11 02:00", "2024-01-11 02:00"),
    ("2024-01-11 21:59", "2024-01-11 18:00"),
])
def test_h4_ny_boundary(t, h4_open):
    o, c = _bounds("H4", t)
    assert o == U(h4_open)
    assert c == o + pd.Timedelta(hours=4)


def test_dst_spring_week():
    # 2024-03-10（週日）夏令時開始。週五仍是冬令時，週日晚起是夏令時。
    assert _bounds("D1", "2024-03-08 15:00") == (U("2024-03-07 22:00"), U("2024-03-08 22:00"))
    assert _bounds("D1", "2024-03-10 21:00") == (U("2024-03-10 21:00"), U("2024-03-11 21:00"))
    assert _bounds("H4", "2024-03-10 21:30") == (U("2024-03-10 21:00"), U("2024-03-11 01:00"))
    assert _bounds("H4", "2024-03-11 13:30") == (U("2024-03-11 13:00"), U("2024-03-11 17:00"))
    # 週日開市前的散點落在 23 小時的那個「交易日」裡，末根 H4 收在紐約 17:00
    assert _bounds("D1", "2024-03-10 20:30") == (U("2024-03-09 22:00"), U("2024-03-10 21:00"))
    assert _bounds("H4", "2024-03-10 20:30") == (U("2024-03-10 18:00"), U("2024-03-10 21:00"))


def test_dst_autumn_week():
    # 2024-11-03（週日）夏令時結束。
    assert _bounds("D1", "2024-11-01 20:00") == (U("2024-10-31 21:00"), U("2024-11-01 21:00"))
    assert _bounds("D1", "2024-11-03 22:00") == (U("2024-11-03 22:00"), U("2024-11-04 22:00"))
    assert _bounds("H4", "2024-11-04 02:00") == (U("2024-11-04 02:00"), U("2024-11-04 06:00"))
    # 25 小時的那天：最後一根 H4 從紐約 17:00 起算到第 24–25 小時，收在 22:00
    assert _bounds("H4", "2024-11-03 21:30") == (U("2024-11-03 21:00"), U("2024-11-03 22:00"))


def test_d1_week_contains_five_trading_days():
    # 一週連續交易 M1（週日 17:00 至週五 17:00 紐約），夏冬各一週
    for start, end in [("2024-07-07 21:00", "2024-07-12 20:59"), ("2024-01-07 22:00", "2024-01-12 21:59")]:
        m1 = _bars(pd.date_range(start, end, freq="1min", tz="UTC"))
        d1 = resample(m1, "D1")
        assert len(d1) == 5
        assert (d1["close_time"] - d1["open_time"] == pd.Timedelta(days=1)).all()
        h4 = resample(m1, "H4")
        assert len(h4) == 30
        assert h4["volume"].sum() == len(m1)


# ---------- 截斷性質（防偷看的地基） ----------

def _random_m1(seed=0):
    rng = np.random.default_rng(seed)
    t = pd.date_range("2024-03-01", "2024-03-20", freq="1min", tz="UTC")
    t = t[rng.random(len(t)) > 0.3]                     # 隨機缺分鐘
    ny = t.tz_convert("America/New_York")
    wk = ny.day_of_week * 1440 + ny.hour * 60 + ny.minute
    t = t[~((wk >= 4 * 1440 + 17 * 60) & (wk < 6 * 1440 + 17 * 60))]   # 週末
    mids = 1.1 + np.cumsum(rng.normal(0, 0.0002, len(t)))
    df = make_m1(t, mids=mids)
    df["volume"] = rng.integers(1, 50, len(t)).astype(float)
    return df


@pytest.mark.parametrize("tf", TIMEFRAMES)
def test_truncation_closed_bars_identical(tf):
    m1 = _random_m1()
    full = resample(m1, tf)
    rng = np.random.default_rng(42)
    cuts = list(pd.to_datetime(rng.choice(m1["time"].to_numpy(), 25), utc=True))
    cuts += [U("2024-03-10 21:00"), U("2024-03-11 01:00"), U("2024-03-08 22:00")]  # 換時當週的邊界
    # 緊貼收盤的切點：收盤前一分與收盤當刻
    near = full.iloc[rng.choice(len(full), min(len(full), 30), replace=False)]["close_time"]
    cuts += list(near - pd.Timedelta(minutes=1)) + list(near)
    for T in cuts:
        pref = resample(m1[m1["time"] < T], tf)
        closed = pref[pref["close_time"] <= T].reset_index(drop=True)
        expect = full[full["close_time"] <= T].reset_index(drop=True)
        pd.testing.assert_frame_equal(closed, expect, check_exact=True)
