import copy
import json
from pathlib import Path

import pandas as pd
import pytest

from fx.data import oanda, store

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "oanda_m1_ba.json").read_text())
SPEC = {"oanda_instrument": "EUR_USD"}


def test_parse_drops_incomplete():
    df = oanda.parse_candles(FIXTURE)
    assert len(df) == 3
    assert df["time"].max() == pd.Timestamp("2024-01-01 22:05", tz="UTC")
    r = df.iloc[1]
    assert (r.bid_open, r.bid_high, r.bid_low, r.bid_close) == (1.10414, 1.10432, 1.10414, 1.10417)
    assert (r.ask_open, r.ask_high, r.ask_low, r.ask_close) == (1.10465, 1.10465, 1.10464, 1.10464)
    assert r.volume == 4.0 and r.source == "oanda"
    assert list(df.columns) == store.M1_COLS


def test_parse_missing_side_raises():
    bad = copy.deepcopy(FIXTURE)
    del bad["candles"][0]["ask"]
    with pytest.raises(oanda.OandaError):
        oanda.parse_candles(bad)


class FakeClient:
    """按 from 時間返回夾具中 >= from 的 K 線（最多 count 根）。"""

    def __init__(self, candles):
        self.candles_all = candles
        self.calls = []

    def candles(self, instrument, start, count):
        self.calls.append(start)
        sel = [c for c in self.candles_all if pd.Timestamp(c["time"]) >= start][:count]
        return {"candles": copy.deepcopy(sel)}


def _series(n, incomplete_last=True):
    t0 = pd.Timestamp("2024-01-02 10:00", tz="UTC")
    out = []
    for i in range(n):
        p = f"{1.1 + i * 1e-5:.5f}"
        out.append({"complete": not (incomplete_last and i == n - 1), "volume": i + 1,
                    "time": (t0 + pd.Timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
                    "bid": {"o": p, "h": p, "l": p, "c": p}, "ask": {"o": p, "h": p, "l": p, "c": p}})
    return out


def test_fetch_paginates_and_rerun_no_duplicates(tmp_path):
    client = FakeClient(_series(12))
    r = oanda.fetch_symbol(client, "EURUSD", SPEC, tmp_path, "2024-01-01T00:00:00Z",
                           page_size=5, flush_pages=1, log=lambda *_: None)
    df = store.read_m1(tmp_path, "EURUSD")
    assert len(df) == 11                       # 第 12 根未收盤不入庫
    assert df["time"].is_unique
    assert r["rows_written"] == 11
    # 重跑：從最後一根的下一分鐘續傳，不產生重複
    oanda.fetch_symbol(client, "EURUSD", SPEC, tmp_path, "2024-01-01T00:00:00Z",
                       page_size=5, log=lambda *_: None)
    assert client.calls[-1] == pd.Timestamp("2024-01-02 10:11", tz="UTC")
    assert len(store.read_m1(tmp_path, "EURUSD")) == 11
    # 那根收盤後再跑：補上一根
    client.candles_all = _series(13)
    oanda.fetch_symbol(client, "EURUSD", SPEC, tmp_path, "2024-01-01T00:00:00Z",
                       page_size=5, log=lambda *_: None)
    df = store.read_m1(tmp_path, "EURUSD")
    assert len(df) == 12 and df["time"].is_unique


def test_overlapping_pages_do_not_duplicate(tmp_path):
    # 即使服務端回了已存在的 K 線，同一時間戳也只留一份
    store.merge_write(tmp_path, "EURUSD", oanda.parse_candles(FIXTURE))
    store.merge_write(tmp_path, "EURUSD", oanda.parse_candles(FIXTURE))
    assert len(store.read_m1(tmp_path, "EURUSD")) == 3


def test_http_error_raises(monkeypatch):
    c = oanda.Client("https://example.invalid", "k", retries=0)

    class R:
        status_code = 401
        text = "unauthorized"

    monkeypatch.setattr(c.session, "get", lambda *a, **k: R())
    with pytest.raises(oanda.OandaError, match="401") as err:
        c.candles("EUR_USD", pd.Timestamp("2024-01-01", tz="UTC"), 10)
    assert isinstance(err.value, oanda.OandaAuthError)
    assert R.text not in str(err.value)
