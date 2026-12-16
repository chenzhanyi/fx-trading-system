"""歷史 M1 專用休市表。只套用明確的來源和品種，不改實時交易或回測政策。"""
from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from .history_catalog import FX_PAIRS

PATH = Path(__file__).resolve().parents[3] / "config" / "history_holidays.csv"
CUTOVER = pd.Timestamp("2024-01-01", tz="UTC")
MINUTE = pd.Timedelta(minutes=1)


def provider(label: str) -> str:
    # 限於目前專案兩個匯入包，不能把未來任意券商歸到 OANDA。
    if label == "archive" or label == "fxcm" or label.startswith("fxcm-"):
        return "FXCM"
    if label in {"oanda", "oanda-gap"}:
        return "OANDA"
    return ""


@dataclass(frozen=True)
class Window:
    start: pd.Timestamp
    end: pd.Timestamp
    state: str
    event: str
    evidence: str


class Calendar:
    def __init__(self, data: bytes):
        self.digest = hashlib.sha256(data).hexdigest()
        self.windows: dict[tuple[str, str], list[Window]] = {}
        rows = csv.DictReader(io.StringIO(data.decode("utf-8")))
        for row in rows:
            source, sym = row["source"], row["symbol"]
            start, end = (pd.Timestamp(row[key], tz="America/New_York").tz_convert("UTC")
                          for key in ("start_ny", "end_ny"))
            if (not sym or source not in {"FXCM", "OANDA"} or not row["evidence"] or not row["event"]
                    or row["state"] not in {"closed", "review"} or not start < end
                    or start != start.floor("min") or end != end.floor("min")):
                raise ValueError(f"無效休市記錄，第 {rows.line_num} 行")
            for instrument in FX_PAIRS if sym == "FX" else (sym,):
                windows = self.windows.setdefault((source, instrument), [])
                if windows and windows[-1].end > start:
                    raise ValueError(f"休市記錄重疊或次序錯誤，第 {rows.line_num} 行")
                windows.append(Window(start, end, row["state"], row["event"], row["evidence"]))
        if not self.windows:
            raise ValueError("歷史休市表為空")

    def mask(self, grid, symbol, source):
        """0 正常交易，1 已證實休市，2 交易時間待核對。左閉右開，保留所有原有報價。"""
        state = np.zeros(len(grid), dtype=np.int8)
        if not len(grid):
            return state
        for w in self.windows.get((source, symbol), ()):
            if w.start > grid[-1]:
                break
            if w.end <= grid[0]:
                continue
            left, right = grid.searchsorted([w.start, w.end])
            state[left:right] = 1 if w.state == "closed" else 2
        return state

    def flags(self, symbol, grid, times, sources, missing):
        """以缺口兩側的實際來源決定日曆。只有已知的匯入邊界可以切換來源。"""
        if sources is None or len(sources) != len(times):
            return np.full(len(grid), 2, dtype=np.int8), "unknown"
        labels = sources.astype(str).to_numpy()
        # 回補商只代表新增分鐘的來源，鄰近空白仍按原年度的供應商判定。
        if (labels == "oanda-gap").any() or (labels == "fxcm-public").any():
            labels = labels.copy()
            labels[(labels == "oanda-gap") | (labels == "fxcm-public")] = "archive"
        if len(pd.unique(labels)) == 1:
            name = provider(labels[0])
            if name:
                return self.mask(grid, symbol, name), name
            return np.full(len(grid), 2, dtype=np.int8), "unknown"
        flags = np.zeros(len(grid), dtype=np.int8)
        if not times.is_monotonic_increasing:
            order = times.argsort()
            times, labels = times[order], labels[order]
        pos = np.flatnonzero(missing)
        right = times.searchsorted(grid[pos])
        masks = {name: self.mask(grid, symbol, name) for name in ("FXCM", "OANDA")}
        # 同一對邊界中間可能缺整年。按邊界分組，避免逐分鐘跑 Python。
        cuts = np.flatnonzero(np.diff(right)) + 1
        for indices in np.split(np.arange(len(pos)), cuts):
            if not len(indices):
                continue
            i, j = pos[indices], right[indices[0]]
            if j == 0 or j == len(times):
                flags[i] = 2
                continue
            a, b = labels[j - 1], labels[j]
            src = provider(a)
            if a == "archive" and b == "oanda" and times[j - 1] < CUTOVER <= times[j]:
                flags[i] = np.where(grid[i] < CUTOVER, masks["FXCM"][i], masks["OANDA"][i])
            elif src and src == provider(b):
                flags[i] = masks[src][i]
            else:
                flags[i] = 2
        return flags, "mixed"

    def references(self, symbol, name, first, last):
        refs, events = set(), set()
        for (src, sym), windows in self.windows.items():
            if symbol == sym and name in (src, "mixed"):
                for w in windows:
                    if w.start <= last and first < w.end:
                        refs.add(w.evidence)
                        events.add(w.event)
        return {"evidence": sorted(refs), "events": sorted(events)}


@lru_cache(maxsize=4)
def _parse(data: bytes) -> Calendar:
    return Calendar(data)


def load() -> Calendar:
    return _parse(PATH.read_bytes())
