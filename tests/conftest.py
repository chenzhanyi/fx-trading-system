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
