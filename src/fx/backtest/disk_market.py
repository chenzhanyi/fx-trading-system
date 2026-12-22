"""Disk-backed M1 and bounded resampling for workstation optimizations."""
from __future__ import annotations

import math
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import pandas as pd

from ..data.resample import NY, OUT_COLS, resample
from ..data.store import M1_COLS, read_m1
from .engine import PX, _ts
from .gate import Gate, M1_STEP, m1_as_bars
from .segments import check_run
from .simulation import _SimulationEngine


# M1 window bounds (rows). Window = largest cached lookback + rows ahead of the request,
# so at most 100_000 + 50_000 rows (~15 MB as a frame, ~100 B per row); requests
# longer than M1_WINDOW_LOOKBACK bypass the window and are assembled per call.
M1_WINDOW_AHEAD = 50_000
M1_WINDOW_LOOKBACK = 100_000


class DiskMarket(Gate):
    def __init__(self, work, data, symbol, warm, end, cost, pip):
        self._bars, self._close_ns, self._now = {}, {}, None
        self.work = Path(work)
        self.data, self.symbol, self.cost, self.pip = data, symbol, cost, pip
        self.warm, self.end = warm, end
        self.sources = []
        source_ids = {}
        self.rows = 0
        # Partition at New York 17:00 on a month boundary. This is a boundary
        # of every supported timeframe, including short DST trading days.
        local = warm.tz_convert(NY).tz_localize(None)
        month = local.normalize().replace(day=1)
        self.windows = []
        left = warm
        while left < end:
            boundary = (month + pd.Timedelta(hours=17)).tz_localize(NY).tz_convert("UTC")
            month += pd.offsets.MonthBegin()
            if boundary <= left:
                continue
            right = min(end, boundary)
            self.windows.append((left, right))
            left = right

        dtypes = {"time": "int64", **dict.fromkeys((*PX, "volume"), "float64"), "source": "int32"}
        with ExitStack() as stack:
            files = {col: stack.enter_context((self.work / col).open("wb")) for col in dtypes}
            latest = None
            for frame in self.frames():
                times = frame["time"]
                if not times.is_monotonic_increasing or (latest is not None and times.iloc[0] < latest):
                    raise ValueError("M1 歷史行情時間順序錯誤")
                latest = times.iloc[-1]
                times.dt.as_unit("ns").astype("int64").to_numpy().tofile(files["time"])
                for col in (*PX, "volume"):
                    frame[col].to_numpy(dtype="float64").tofile(files[col])
                codes, values = pd.factorize(frame["source"].astype(str))
                mapping = []
                for source in values:
                    if source not in source_ids:
                        source_ids[source] = len(self.sources)
                        self.sources.append(source)
                    mapping.append(source_ids[source])
                np.asarray(mapping, dtype="int32")[codes].tofile(files["source"])
                self.rows += len(frame)
        if not self.rows:
            raise ValueError("回測區間內沒有 M1 數據")
        # Plain ndarray views of the read-only maps: same memory and dtype, no copy; the
        # view keeps the map alive. Element reads give the same NumPy scalars as the
        # memmap did, and the engine never relies on the memmap subclass.
        self.columns = {col: np.asarray(np.memmap(self.work / col, dtype=dtype, mode="r", shape=(self.rows,)))
                        for col, dtype in dtypes.items()}
        # M1 window: a prebuilt bars frame for rows [lo, hi) of the maps (see bars()).
        self._m1_window, self._m1_span, self._m1_lookback = None, (0, 0), 0

    def frames(self):
        years = {}  # each year's file is decoded once per pass, not once per window
        for start, end in self.windows:
            last = end - M1_STEP if end == self.end else end
            for year in [y for y in years if y < start.year]:
                del years[year]
            for year in range(start.year, last.year + 1):
                if year not in years:
                    frame = read_m1(self.data, self.symbol, [year], columns=M1_COLS)
                    if not frame.empty:
                        years[year] = frame
            # Same rows as the former per-window filtered read: ">= start" and "< end"
            # ("<= last" for the final window); concat below drops the index either way.
            frames = [frame[(frame["time"] >= start)
                            & ((frame["time"] <= last) if end == self.end else (frame["time"] < last))]
                      for year, frame in years.items() if start.year <= year <= last.year]
            if frames and any(len(frame) for frame in frames):
                yield self.cost.apply(pd.concat(frames, ignore_index=True), self.pip)

    def _table(self, tf):
        if tf not in self._bars:
            bars = pd.concat((resample(frame, tf) for frame in self.frames()), ignore_index=True)
            self._bars[tf] = bars
            self._close_ns[tf] = bars["close_time"].dt.as_unit("ns").astype("int64").to_numpy()
        return self._bars[tf], self._close_ns[tf]

    def _m1_frame(self, section):
        """M1 rows of `section` in the gate's bars format (the reference assembly)."""
        values = {col: np.asarray(self.columns[col][section]) for col in (*PX, "volume")}
        values["time"] = pd.to_datetime(self.columns["time"][section], utc=True)
        values["source"] = [self.sources[i] for i in self.columns["source"][section]]
        return m1_as_bars(pd.DataFrame(values))[OUT_COLS]

    def bars(self, tf, n):
        if tf != "M1":
            return super().bars(tf, n)
        if int(n) < 1:
            raise ValueError("n 必須 ≥ 1")
        end = int(self.columns["time"].searchsorted(self.now.value - M1_STEP.value, side="right"))
        start = max(0, end - int(n))
        if start == end or end - start > M1_WINDOW_LOOKBACK:
            return self._m1_frame(slice(start, end))
        lo, hi = self._m1_span
        if not lo <= start < end <= hi:
            # Rebuild the window with the reference assembly. Every column is computed
            # row by row, so a slice of the window equals assembling that slice directly.
            self._m1_lookback = max(self._m1_lookback, end - start)
            lo, hi = max(0, end - self._m1_lookback), min(self.rows, end + M1_WINDOW_AHEAD)
            self._m1_window = None
            self._m1_window, self._m1_span = self._m1_frame(slice(lo, hi)), (lo, hi)
        return self._m1_window.iloc[start - lo:end - lo].copy().reset_index(drop=True)

    def decisions(self, tf, start, end):
        if tf == "M1":
            dates = self.columns["time"]
            first = dates.searchsorted(start.value, side="left")
            last = dates.searchsorted(end.value - M1_STEP.value, side="right")
            return dates[first:last]
        bars, closes = self._table(tf)
        first = bars["open_time"].searchsorted(start, side="left")
        last = closes.searchsorted(end.value, side="right")
        return closes[first:last]


class _DiskEngine(_SimulationEngine):
    def _process(self, decisions, snap_times=()):
        for decision in decisions:
            ns = int(decision) + (M1_STEP.value if self.tf == "M1" else 0)
            self._advance(int(np.searchsorted(self.t, ns, side="left")))
            if self.order is not None:
                self._expire_due(ns, True)
            now = _ts(ns)
            self.gate._set_now(now)
            self._decide(now)
        self._advance(len(self.t))
        if self.order is not None:
            self._expire_due(self.end.value, False)


def run_disk_backtest(work, data, strategy, *, warm, symbol, spec, timeframe, start, end, cost,
                      sizing, initial_balance, segments):
    if not math.isfinite(initial_balance) or initial_balance <= 0:
        raise ValueError("初始資金必須為正")
    check_run(segments, start, end, None, symbol=symbol, timeframe=timeframe)
    engine = _DiskEngine.__new__(_DiskEngine)
    engine._init_execution(strategy, symbol, spec, timeframe, start, cost, sizing, initial_balance)
    engine.gate = DiskMarket(work, data, symbol, warm, end, cost, engine.pip)
    engine.end = end
    engine.t = engine.gate.columns["time"]
    (engine.bo, engine.bh, engine.bl, engine.bc,
     engine.ao, engine.ah, engine.al, engine.ac) = (engine.gate.columns[col] for col in PX)
    engine.cursor = int(engine.t.searchsorted(start.value))
    engine.decisions = engine.gate.decisions(timeframe, start, end)
    engine.snap_times = ()
    return engine.run(), engine.gate.rows
