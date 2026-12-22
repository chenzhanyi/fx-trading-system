"""K 線按時間窗口取數：M1 讀 data/m1，其他週期讀 data/derived（由 build-derived 生成）。

按 (週期, 品種, 年) 緩存成 numpy 數組。跨年窗口和資料起點共用同一次派生行情發布。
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


def available_years(data_dir: Path, tf: str, symbol: str, *, directory=None) -> list[int]:
    if tf == "M1":
        return store.years_available(data_dir, symbol)
    return derived.available_years(data_dir, symbol, tf, directory=directory)


class BarStore:
    def __init__(self, data_dir: Path, max_cached: int = 16):
        self.data_dir = Path(data_dir)
        self.max_cached = max_cached
        self._cache: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def _read(self, tf, symbol, read):
        return derived.read_snapshot(self.data_dir, symbol, read, include_m1=tf == "M1")

    def _load_year(self, tf: str, symbol: str, year: int, *, snapshot=None) -> dict | None:
        if snapshot is None:
            return self._read(tf, symbol, lambda s: self._load_year(tf, symbol, year, snapshot=s))
        directory = snapshot.directory(tf)
        f = directory / f"{year}.parquet"
        changes = derived.affected_files(self.data_dir, symbol, tf, year)
        if not f.is_file() and not changes:
            return None
        key = (tf, symbol, year)
        paths = ([f] if f.is_file() else []) + changes
        if changes and tf != "M1":
            paths += store.m1_files(self.data_dir, symbol, [year, year + 1])
        stamps = [(p.name, p.stat()) for p in paths]
        generation = "" if tf == "M1" else snapshot.generation
        identity = (generation, tuple((name, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size) for name, st in stamps))
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[0] == identity:
                self._cache.move_to_end(key)
                return hit[1]
        cols = [f"{s}_{x}" for s in SIDES for x in FIELDS]
        tcol = "time" if tf == "M1" else "open_time"
        if tf == "M1":
            df = store.read_m1(self.data_dir, symbol, [year], columns=[tcol, *cols])
        else:
            df = derived.read_year(self.data_dir, symbol, tf, year, columns=[tcol, *cols, "close_time"],
                                   directory=directory)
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
            self._cache[key] = (identity, arr)
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_cached:
                self._cache.popitem(last=False)
        return arr

    def data_start(self, tf: str, symbol: str) -> int | None:
        def load(snapshot):
            years = available_years(self.data_dir, tf, symbol, directory=snapshot.directory(tf))
            return self._first_time(tf, symbol, snapshot, years)
        return self._read(tf, symbol, load)

    def _first_time(self, tf, symbol, snapshot, years):
        for y in years:
            a = self._load_year(tf, symbol, y, snapshot=snapshot)
            if a is not None and len(a["t"]):
                return int(a["t"][0])
        return None

    def window(self, tf: str, symbol: str, t_from: int, t_to: int, *, allow, limit: int = 5000,
               keep: str = "end", digits: int = 5, include_data_start: bool = False) -> dict:
        """open_time ∈ [t_from, t_to) 且 allow(open, close) 為真的 K 線（UTC 秒）。

        超過 limit 根時，keep="end" 保留最後 limit 根，"start" 保留最前 limit 根。
        """
        limit = max(1, min(int(limit), MAX_BARS))
        first_year = pd.Timestamp(t_from, unit="s", tz="UTC").year - 1
        last_year = pd.Timestamp(max(t_to - 1, t_from), unit="s", tz="UTC").year

        def load(snapshot):
            years = available_years(self.data_dir, tf, symbol, directory=snapshot.directory(tf))
            parts = []
            for y in years:
                if not first_year <= y <= last_year:
                    continue
                a = self._load_year(tf, symbol, y, snapshot=snapshot)
                if a is None:
                    continue
                lo = int(np.searchsorted(a["t"], t_from, side="left"))
                hi = int(np.searchsorted(a["t"], t_to, side="left"))
                if hi > lo:
                    parts.append({k: v[lo:hi] for k, v in a.items()})
            return parts, self._first_time(tf, symbol, snapshot, years) if include_data_start else None

        parts, data_start = self._read(tf, symbol, load)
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
        if include_data_start:
            out["data_start"] = data_start
        return out
