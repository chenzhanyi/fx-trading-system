"""K 線按時間窗口取數：M1 讀 data/m1，其他週期讀 data/derived（由 build-derived 生成）。

只讀，不合成、不寫盤。按 (週期, 品種, 年) 緩存成 numpy 數組，文件變了（mtime）就重讀。
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path

import numpy as np
import pandas as pd

from ..data import derived, store

TIMEFRAMES = ["M1", "M5", "M15", "H1", "H4", "D1"]
TF_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600, "H4": 14400, "D1": 86400}
SIDES = ("bid", "ask")
FIELDS = ("open", "high", "low", "close")
MAX_BARS = 20000


def _year_file(data_dir: Path, tf: str, symbol: str, year: int) -> Path:
    if tf == "M1":
        return Path(data_dir) / "m1" / symbol / f"{year}.parquet"
    return Path(data_dir) / "derived" / tf / symbol / f"{year}.parquet"


def _year_dir(data_dir: Path, tf: str, symbol: str) -> Path:
    return _year_file(data_dir, tf, symbol, 0).parent


def available_years(data_dir: Path, tf: str, symbol: str) -> list[int]:
    if tf == "M1":
        return store.years_available(data_dir, symbol)
    return derived.available_years(data_dir, symbol, tf)


class BarStore:
    def __init__(self, data_dir: Path, max_cached: int = 16):
        self.data_dir = Path(data_dir)
        self.max_cached = max_cached
        self._cache: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def _load_year(self, tf: str, symbol: str, year: int) -> dict | None:
        f = _year_file(self.data_dir, tf, symbol, year)
        changes = derived.affected_files(self.data_dir, symbol, tf, year)
        if not f.is_file() and not changes:
            return None
        key = (tf, symbol, year)
        paths = ([f] if f.is_file() else []) + changes
        if changes and tf != "M1":
            paths += store.m1_files(self.data_dir, symbol, [year, year + 1])
        mtime = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in paths)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[0] == mtime:
                self._cache.move_to_end(key)
                return hit[1]
        cols = [f"{s}_{x}" for s in SIDES for x in FIELDS]
        tcol = "time" if tf == "M1" else "open_time"
        if tf == "M1":
            df = store.read_m1(self.data_dir, symbol, [year], columns=[tcol, *cols])
        else:
            df = derived.read_year(self.data_dir, symbol, tf, year, columns=[tcol, *cols, "close_time"])
        df = df.sort_values(tcol, kind="stable")
        ot = pd.to_datetime(df[tcol], utc=True).to_numpy("datetime64[ns]").view("int64") // 10**9
        if tf == "M1":
            ct = ot + 60
        else:
            ct = pd.to_datetime(df["close_time"], utc=True).to_numpy("datetime64[ns]").view("int64") // 10**9
        arr = {"t": ot.astype("int64"), "ct": ct.astype("int64")}
        for c in cols:
            arr[c] = df[c].to_numpy("float64")
        with self._lock:
            self._cache[key] = (mtime, arr)
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_cached:
                self._cache.popitem(last=False)
        return arr

    def data_start(self, tf: str, symbol: str) -> int | None:
        years = available_years(self.data_dir, tf, symbol)
        for y in years:
            a = self._load_year(tf, symbol, y)
            if a is not None and len(a["t"]):
                return int(a["t"][0])
        return None

    def window(self, tf: str, symbol: str, t_from: int, t_to: int, *, allow, limit: int = 5000,
               keep: str = "end", digits: int = 5) -> dict:
        """open_time ∈ [t_from, t_to) 且 allow(open, close) 為真的 K 線（UTC 秒）。

        超過 limit 根時，keep="end" 保留最後 limit 根，"start" 保留最前 limit 根。
        """
        limit = max(1, min(int(limit), MAX_BARS))
        years = [y for y in available_years(self.data_dir, tf, symbol)
                 if pd.Timestamp(t_from, unit="s", tz="UTC").year - 1 <= y
                 <= pd.Timestamp(max(t_to - 1, t_from), unit="s", tz="UTC").year]
        parts = []
        for y in years:
            a = self._load_year(tf, symbol, y)
            if a is None:
                continue
            lo = int(np.searchsorted(a["t"], t_from, side="left"))
            hi = int(np.searchsorted(a["t"], t_to, side="left"))
            if hi > lo:
                parts.append({k: v[lo:hi] for k, v in a.items()})
        if parts:
            cat = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
        else:
            cat = {k: np.empty(0, "int64" if k in ("t", "ct") else "float64")
                   for k in ("t", "ct", *[f"{s}_{x}" for s in SIDES for x in FIELDS])}
        mask = allow(cat["t"], cat["ct"])
        clipped = bool(len(mask) and not mask.all())
        cat = {k: v[mask] for k, v in cat.items()}
        n = len(cat["t"])
        truncated = n > limit
        if truncated:
            sl = slice(n - limit, n) if keep == "end" else slice(0, limit)
            cat = {k: v[sl] for k, v in cat.items()}
        out = {"t": cat["t"].tolist(), "ct": cat["ct"].tolist()}
        nd = int(digits) + 1
        for s in SIDES:
            for x in FIELDS:
                out[f"{s[0]}{x[0]}"] = np.round(cat[f"{s}_{x}"], nd).tolist()
        out.update({"n": len(out["t"]), "truncated": truncated, "clipped": clipped})
        return out
