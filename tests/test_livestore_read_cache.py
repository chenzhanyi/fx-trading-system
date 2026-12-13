"""LiveStore.read 的檔案快取：寫入即見、回傳值互不影響、與直接 pyarrow 過濾讀法逐格相同。"""
import numpy as np
import pandas as pd
import pytest

from fx.bridge.livestore import LIVE_COLS, LiveStore

SRC, SYM = "fxcm-test01", "EURUSD"
T0 = pd.Timestamp("2026-12-02T10:00:00Z")


def _rows(minutes, price=1.1):
    out = []
    for i in minutes:
        row = {c: np.nan for c in LIVE_COLS}
        t = T0 + pd.Timedelta(minutes=i)
        row.update(time=t, bid_open=price, bid_high=price, bid_low=price, bid_close=price + i * 1e-5,
                   ticks=1, spread_n=1, backfill=False, ask_rule="live_avg", digits=5, point=1e-5,
                   offset_s=0, offset_from="", time_server=0, recv_time=t + pd.Timedelta(seconds=61))
        out.append(row)
    return pd.DataFrame(out, columns=LIVE_COLS)


def _uncached(store, start, end):
    """舊讀法：每次直接讀檔、交給 pyarrow 過濾。"""
    fresh = LiveStore(store.root)
    fresh._read_part = lambda f, s, e, filters: pd.read_parquet(f, filters=filters or None)
    return fresh.read(SRC, SYM, start=start, end=end)


def test_write_is_seen_and_matches_uncached_reads(tmp_path):
    store = LiveStore(tmp_path)
    store.write(SRC, SYM, _rows(range(0, 30)))
    first = store.read(SRC, SYM)
    assert len(first) == 30
    store.write(SRC, SYM, _rows(range(30, 50)))
    assert len(store.read(SRC, SYM)) == 50
    for start, end in [(None, None), (T0 + pd.Timedelta(minutes=5), None), (None, T0 + pd.Timedelta(minutes=40)),
                       (T0 + pd.Timedelta(minutes=10), T0 + pd.Timedelta(minutes=11)),
                       (T0 + pd.Timedelta(days=3), None)]:
        pd.testing.assert_frame_equal(store.read(SRC, SYM, start=start, end=end), _uncached(store, start, end))


def test_returned_frames_do_not_touch_the_cache(tmp_path):
    store = LiveStore(tmp_path)
    store.write(SRC, SYM, _rows(range(0, 10)))
    a = store.read(SRC, SYM, start=T0)
    a.loc[:, "bid_close"] = -1.0
    b = store.read(SRC, SYM, start=T0)
    assert (b["bid_close"] > 0).all()


def test_naive_time_column_falls_back_to_pyarrow_filtering(tmp_path):
    store = LiveStore(tmp_path)
    store.write(SRC, SYM, _rows(range(0, 10)))
    f = next((tmp_path / SRC / SYM / "m1" / "day").glob("*.parquet"))
    raw = pd.read_parquet(f)
    raw["time"] = raw["time"].dt.tz_localize(None)
    raw.to_parquet(f, index=False)
    start = (T0 + pd.Timedelta(minutes=3)).tz_localize(None)
    try:
        expected = pd.read_parquet(f, filters=[("time", ">=", pd.Timestamp(start).tz_localize("UTC"))])
    except Exception as exc:                       # 舊讀法本身怎樣，新讀法就怎樣
        with pytest.raises(type(exc)):
            store.read(SRC, SYM, start=start)
        return
    assert len(store.read(SRC, SYM, start=start)) == len(expected)
