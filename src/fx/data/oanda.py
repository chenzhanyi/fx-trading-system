"""OANDA v20 M1 買賣雙報價下載：只收 complete 的 K 線，可斷點續傳。"""
from __future__ import annotations

import time
from pathlib import Path

import pandas as pd
import requests

from . import store

ONE_MIN = pd.Timedelta(minutes=1)


class OandaError(RuntimeError):
    pass


class OandaAuthError(OandaError):
    """行情接口拒絕了目前的授權。"""


def parse_candles(payload: dict) -> pd.DataFrame:
    """v20 candles（price=BA）回應 → 統一格式。incomplete 的 K 線丟掉。"""
    rows = []
    for c in payload.get("candles", []):
        if not c.get("complete", False):
            continue
        if "bid" not in c or "ask" not in c:
            raise OandaError(f"K 線缺 bid/ask：{c.get('time')}")
        b, a = c["bid"], c["ask"]
        rows.append({
            "time": c["time"],
            "bid_open": b["o"], "bid_high": b["h"], "bid_low": b["l"], "bid_close": b["c"],
            "ask_open": a["o"], "ask_high": a["h"], "ask_low": a["l"], "ask_close": a["c"],
            "volume": c["volume"], "source": "oanda",
        })
    if not rows:
        return pd.DataFrame(columns=store.M1_COLS)
    return store.normalize(pd.DataFrame(rows))


def has_incomplete(payload: dict) -> bool:
    return any(not c.get("complete", False) for c in payload.get("candles", []))


class Client:
    def __init__(self, base_url: str, key: str, timeout: float = 30, retries: int = 4):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        self.session.trust_env = False          # 直連，不吃系統代理
        self.session.headers["Authorization"] = f"Bearer {key}"

    def candles(self, instrument: str, start: pd.Timestamp, count: int) -> dict:
        url = f"{self.base_url}/v3/instruments/{instrument}/candles"
        params = {"price": "BA", "granularity": "M1", "count": count,
                  "from": start.strftime("%Y-%m-%dT%H:%M:%SZ")}
        last = None
        for attempt in range(self.retries + 1):
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as e:
                last = f"連線失敗：{type(e).__name__}"
            else:
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 401:
                    raise OandaAuthError("OANDA 行情授權失敗（HTTP 401）")
                # 回應正文可能含帳戶信息以外的錯誤描述；不含 key
                last = f"HTTP {r.status_code}：{r.text[:200]}"
                if r.status_code not in (429, 500, 502, 503, 504):
                    break
            time.sleep(min(2 ** attempt, 20))
        raise OandaError(f"OANDA 請求失敗（{instrument} from {params['from']}）：{last}")


def last_oanda_time(data_dir: Path, symbol: str) -> pd.Timestamp | None:
    for y in reversed(store.years_available(data_dir, symbol)):
        files = store.m1_files(data_dir, symbol, [y])
        if not files:
            continue
        stamps = []
        for path in reversed(files):
            frame = pd.read_parquet(path, columns=["time", "source"], filters=[("source", "==", "oanda")])
            if len(frame):
                stamps.append(frame.time.max())
                # 月份增量按時間遞增，另需核對原年度檔的末端。
                if path != files[0] and len(files[0].stem) == 4:
                    base = pd.read_parquet(files[0], columns=["time"], filters=[("source", "==", "oanda")])
                    if len(base):
                        stamps.append(base.time.max())
                return max(stamps)
    return None


def fetch_symbol(client, symbol: str, spec: dict, data_dir: Path, start: str,
                 page_size: int = 5000, flush_pages: int = 20, log=print, *,
                 max_pages=None, publish=None) -> dict:
    """從已存 OANDA 數據的下一分鐘（或 start）續傳到最新一根 complete 的 K 線。"""
    last = last_oanda_time(data_dir, symbol)
    cur = pd.Timestamp(start) if last is None else last + ONE_MIN
    if cur.tzinfo is None:
        cur = cur.tz_localize("UTC")
    buf, pages, total = [], 0, 0

    def flush():
        nonlocal buf, total
        if buf:
            df = pd.concat(buf, ignore_index=True)
            total += publish(df) if publish else store.append_missing(data_dir, symbol, df)
            log(f"{symbol} OANDA 已寫入至 {df['time'].max()}（本次累計 {total} 行）")
            buf = []

    while True:
        payload = client.candles(spec["oanda_instrument"], cur, page_size)
        if payload.get("instrument", spec["oanda_instrument"]) != spec["oanda_instrument"]:
            raise OandaError("OANDA 品種不一致")
        df = parse_candles(payload)
        pages += 1
        if len(df):
            if (not df.time.is_monotonic_increasing or df.time.min() < cur
                    or df.time.max() >= pd.Timestamp.now(tz="UTC").floor("min")):
                raise OandaError("OANDA 回傳時間不符合續傳區間")
            buf.append(df)
            cur = df["time"].max() + ONE_MIN
        if pages % flush_pages == 0:
            flush()
        # 到盡頭：碰到未收盤的 K 線，或這頁不滿
        more = bool(len(df) and not has_incomplete(payload) and len(payload.get("candles", [])) >= page_size)
        if not more or (max_pages is not None and pages >= max_pages):
            break
    flush()
    return {"pages": pages, "rows_written": total, "last": str(last_oanda_time(data_dir, symbol)), "more": more}
