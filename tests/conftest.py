import numpy as np
import pandas as pd
import pytest


def make_m1(times, mids=None, spread=0.0002, volume=1.0, source="archive"):
    """由時間與中間價造 M1；每根 high=mid+0.0005、low=mid-0.0005。"""
    t = pd.DatetimeIndex(pd.to_datetime(times, utc=True))
    mids = np.arange(len(t), dtype=float) * 0.0001 + 1.1 if mids is None else np.asarray(mids, float)
    half = spread / 2
    df = pd.DataFrame({"time": t})
    for side, sgn in (("bid", -1), ("ask", 1)):
        df[f"{side}_open"] = mids + sgn * half
        df[f"{side}_high"] = mids + 0.0005 + sgn * half
        df[f"{side}_low"] = mids - 0.0005 + sgn * half
        df[f"{side}_close"] = mids + 0.0001 + sgn * half
    df["volume"] = float(volume)
    df["source"] = source
    return df


@pytest.fixture
def m1_factory():
    return make_m1


def random_walk_m1(start="2024-03-04", days=12, seed=0, gap_frac=0.05, spread_pips=(0.5, 3.0)):
    """合成隨機遊走 M1：含週末休市、隨機缺分鐘、變動點差；高低價隨機。"""
    rng = np.random.default_rng(seed)
    t = pd.date_range(start, periods=days * 1440, freq="1min", tz="UTC")
    ny = t.tz_convert("America/New_York")
    wk = ny.day_of_week * 1440 + ny.hour * 60 + ny.minute
    t = t[~((wk >= 4 * 1440 + 17 * 60) & (wk < 6 * 1440 + 17 * 60))]
    t = t[rng.random(len(t)) > gap_frac]
    n = len(t)
    o = 1.1 + np.cumsum(rng.normal(0, 0.00015, n))
    c = o + rng.normal(0, 0.0001, n)
    h = np.maximum(o, c) + rng.exponential(0.00008, n)
    lo = np.minimum(o, c) - rng.exponential(0.00008, n)
    spr = rng.uniform(*spread_pips, n) * 0.0001
    df = pd.DataFrame({"time": t})
    for f, v in (("open", o), ("high", h), ("low", lo), ("close", c)):
        df[f"bid_{f}"] = v
        df[f"ask_{f}"] = v + spr
    df["volume"] = rng.integers(1, 50, n).astype(float)
    df["source"] = "archive"
    return df


SPEC = {"pip_size": 0.0001, "contract_size": 100000, "min_lot": 0.01, "lot_step": 0.01,
        "quote_currency": "USD"}
