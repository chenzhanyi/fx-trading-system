"""Append-only execution path for closed M1 market updates."""
from __future__ import annotations

import logging
from typing import NamedTuple
import numpy as np
import pandas as pd

from ..backtest.engine import PX, _Engine
from ..backtest.gate import Gate, M1_STEP
from ..data.resample import OUT_COLS, TIMEFRAMES, resample
from .execution import ForwardExecution, IncrementalAuditError

PRICE_ATTRS = dict(zip(PX, ("bo", "bh", "bl", "bc", "ao", "ah", "al", "ac")))


class _PrefixSnapshot(NamedTuple):
    index: np.ndarray
    columns: dict
    names: tuple
    used: int
    capacity: int
    index_dtype: object
    dtypes: dict
    source: object


class _PrefixValues(NamedTuple):
    index: np.ndarray
    columns: dict
    names: tuple
    index_dtype: object
    dtypes: dict
    source: object


def _input_values(series):
    if isinstance(series.dtype, pd.api.extensions.ExtensionDtype):
        return series.to_numpy(dtype=object, copy=False)
    return series.to_numpy(copy=False)


class _TypedFrameBuffer:
    """Geometrically grown, dtype-preserving columns for a gate table."""

    def __init__(self, columns):
        self.columns = tuple(columns)
        self.used = self.capacity = 0
        self.arrays = {}
        self.dtypes = {}

    @staticmethod
    def _values(series):
        dtype = series.dtype
        if isinstance(dtype, pd.DatetimeTZDtype):
            return series.array.asi8.copy(), dtype
        if isinstance(dtype, pd.api.extensions.ExtensionDtype):
            # Nullable integer arrays must not pass through a float64 ndarray:
            # that loses integer precision above 2**53. Object scalars preserve
            # Python integers and pd.NA exactly, then frame() restores the dtype.
            return series.astype(object).to_numpy(copy=True), dtype
        values = series.to_numpy(copy=False)
        if values.dtype.kind in "OUS":
            values = values.astype(object, copy=False)
        return values, dtype

    def _reserve(self, needed):
        if needed <= self.capacity:
            return
        cap = max(16, self.capacity)
        while cap < needed:
            cap *= 2
        for name, old in list(self.arrays.items()):
            new = np.empty(cap, dtype=old.dtype)
            new[:self.used] = old[:self.used]
            self.arrays[name] = new
        self.capacity = cap

    def append(self, frame, *, replace_last=False):
        data = {name: self._values(frame[name]) for name in self.columns}
        n = len(frame["open_time"])
        if not n:
            return
        old_used = self.used - (1 if replace_last else 0)
        self._reserve(old_used + n)
        for name, (values, dtype) in data.items():
            if name not in self.arrays:
                self.arrays[name] = np.empty(self.capacity, dtype=values.dtype)
                self.dtypes[name] = dtype
            self.arrays[name][old_used:old_used+n] = values
        self.used = old_used + n

    def dtype_matches(self, frame):
        return all(name in self.dtypes and self.dtypes[name] == frame[name].dtype
                   for name in self.columns)

    def frame(self, start=0, stop=None):
        stop = self.used if stop is None else min(stop, self.used)
        out = {}
        for name in self.columns:
            values = self.arrays[name][start:stop]
            dtype = self.dtypes[name]
            if isinstance(dtype, pd.DatetimeTZDtype):
                unit = dtype.unit
                values = pd.to_datetime(values, unit=unit, utc=True)
                out[name] = pd.Series(values, dtype=dtype, copy=False)
            else:
                out[name] = pd.Series(values, dtype=dtype, copy=False)
        return pd.DataFrame(out, columns=self.columns)

    def values(self, name):
        return self.arrays[name][:self.used]


class _IncrementalGate(Gate):
    """Gate with typed append-only timeframe buffers and bounded bar copies."""

    def __init__(self, first_suffix):
        super().__init__(first_suffix.iloc[:0])
        self._bars = {}
        self._close_ns = {}
        self._buffers = {}
        self._m1_buffer = _TypedFrameBuffer(OUT_COLS)
        self._buffers["M1"] = self._m1_buffer
        self._m1_dtype = first_suffix["time"].dtype
        self._close_used = {}
        self._close_capacity = {}
        self._open_ns = {}

    def append(self, suffix):
        if suffix.empty:
            return True
        fresh_m1 = self._m1_columns(suffix)
        # Reject a schema transition before mutating any gate buffer. The owner
        # can then use the reference engine and reseed from the complete input.
        if self._m1_buffer.used and not all(
                name in self._m1_buffer.dtypes and self._m1_buffer.dtypes[name] == series.dtype
                for name, series in fresh_m1.items()):
            return False
        self._m1_buffer.append(fresh_m1)
        self._m1 = None
        self._refresh_close("M1", fresh_m1)
        for tf in tuple(self._buffers):
            if tf == "M1":
                continue
            buffer = self._buffers[tf]
            count = buffer.used
            tail = buffer.frame(count - 1, count)
            first = suffix["time"].iloc[0]
            same = tail.iloc[0]["open_time"] <= first < tail.iloc[0]["close_time"]
            replaced = False
            if same:
                start = int(np.searchsorted(self._open_ns["M1"][:self._close_used["M1"]],
                                            tail.iloc[0]["open_time"].value, side="left"))
                tail_m1 = self._m1_bars_for_range(start)
                added = resample(tail_m1, tf)
                if not buffer.dtype_matches(added):
                    self._rebuild_timeframe(tf)
                    continue
                buffer.append(added, replace_last=True)
                replaced = True
            else:
                added = resample(suffix, tf)
                if len(added):
                    if not buffer.dtype_matches(added):
                        self._rebuild_timeframe(tf)
                        continue
                    buffer.append(added)
            self._refresh_close(tf, added, replaced=replaced)
        return True

    def _rebuild_timeframe(self, tf):
        market = self._m1_buffer.frame().rename(columns={"open_time": "time"})
        market["time"] = pd.Series(market["time"].array, dtype=self._m1_dtype)
        bars = resample(market, tf)
        buffer = _TypedFrameBuffer(bars.columns)
        buffer.append(bars)
        self._buffers[tf] = buffer
        self._refresh_close(tf, bars, initial=True)

    def _m1_bars_for_range(self, start):
        prior = self._m1_buffer.frame(start)
        prior = prior.rename(columns={"open_time": "time"})
        prior["time"] = pd.Series(prior["time"].array, dtype=self._m1_dtype)
        return prior

    @staticmethod
    def _m1_columns(m1):
        # Keep the hot M1 path columnar: m1_as_bars copies, selects, and resets an index.
        source = m1["source"] if "source" in m1 else pd.Series("", index=m1.index)
        return {
            "open_time": m1["time"], "close_time": m1["time"] + M1_STEP,
            **{name: m1[name] for name in PX}, "volume": m1["volume"], "source": source,
        }

    def _refresh_close(self, tf, added, *, replaced=False, initial=False):
        values = added["close_time"].to_numpy("datetime64[ns]").view("int64")
        old = self._close_ns.get(tf)
        used = self._close_used.get(tf, 0)
        offset = 0 if initial else used - (1 if replaced else 0)
        needed = offset + len(values)
        cap = self._close_capacity.get(tf, 0)
        if needed > cap:
            new_cap = max(16, cap)
            while new_cap < needed:
                new_cap *= 2
            arr = np.empty(new_cap, dtype=np.int64)
            if old is not None:
                arr[:offset] = old[:offset]
            self._close_ns[tf] = arr
            opens = np.empty(new_cap, dtype=np.int64)
            if tf in self._open_ns:
                opens[:offset] = self._open_ns[tf][:offset]
            self._open_ns[tf] = opens
            self._close_capacity[tf] = new_cap
        elif old is None:
            new_cap = max(16, needed)
            self._close_ns[tf] = np.empty(new_cap, dtype=np.int64)
            self._open_ns[tf] = np.empty(new_cap, dtype=np.int64)
            self._close_capacity[tf] = new_cap
        self._close_ns[tf][offset:needed] = values
        self._open_ns[tf][offset:needed] = added["open_time"].to_numpy("datetime64[ns]").view("int64")
        self._close_used[tf] = needed

    def _ensure(self, tf):
        if tf in self._buffers:
            return
        if tf == "M1":
            bars = self._m1_buffer.frame()
        elif tf in TIMEFRAMES:
            market = self._m1_buffer.frame().rename(columns={"open_time": "time"})
            market["time"] = pd.Series(market["time"].array, dtype=self._m1_dtype)
            bars = resample(market, tf)
        else:
            raise ValueError(f"未知週期 {tf}")
        buffer = _TypedFrameBuffer(bars.columns)
        buffer.append(bars)
        self._buffers[tf] = buffer
        self._close_used[tf] = 0
        self._refresh_close(tf, bars, initial=True)

    def _table(self, tf):
        self._ensure(tf)
        bars = self._buffers[tf].frame()
        return bars, self._close_ns[tf][:self._close_used[tf]]

    def bars(self, tf, n):
        if int(n) < 1:
            raise ValueError("n 必須 ≥ 1")
        self._ensure(tf)
        buffer = self._buffers[tf]
        close = self._close_ns[tf][:self._close_used[tf]]
        k = int(np.searchsorted(close, self.now.value, side="right"))
        return buffer.frame(max(0, k - int(n)), k).reset_index(drop=True)

    def close_window(self, tf, previous_end, end, start):
        self._ensure(tf)
        close_ns = self._close_ns[tf][:self._close_used[tf]]
        lo = int(np.searchsorted(close_ns, previous_end.value, side="right"))
        hi = int(np.searchsorted(close_ns, end.value, side="right"))
        open_ns = self._open_ns[tf][lo:hi]
        mask = open_ns >= start.value
        return self._buffers[tf].values("close_time")[lo:hi][mask]


def _bit_equal(left, right):
    return left.dtype == right.dtype and left.shape == right.shape and left.tobytes() == right.tobytes()


def _frame_bit_equal(left, right):
    if list(left.columns) != list(right.columns) or len(left) != len(right):
        return False
    if not left.dtypes.equals(right.dtypes):
        return False
    if not left.equals(right):
        return False
    for col in left.select_dtypes(include=["number"]).columns:
        if not _bit_equal(left[col].to_numpy(), right[col].to_numpy()):
            return False
    return True


class IncrementalExecution(ForwardExecution):
    """ForwardExecution that consumes only the newly appended input rows."""

    def __init__(self, config, strategy, *, audit_every=0, audit_rounds=0):
        super().__init__(config, strategy)
        self.audit_every = audit_every
        self._input_len = 0
        self._audit_advances = int(audit_rounds)
        self._audit_on_next_advance = bool(audit_every)
        self._capacity = 0
        self._used = 0
        self._columns = {}
        self._last_input_rows = None
        self._needs_seed = False
        self._last_fallback_reason = None

    @staticmethod
    def _prefix_values(market):
        """Extract the current market columns once for validation and append."""
        columns = [name for name in ("time", *PX, "volume") if name in market.columns]
        arrays = {}
        dtypes = {}
        for name in columns:
            series = market[name]
            arrays[name] = (series.array.asi8 if name == "time" and
                            isinstance(series.dtype, pd.DatetimeTZDtype) else _input_values(series))
            dtypes[name] = series.dtype
        source = market["source"].array if "source" in market else None
        return _PrefixValues(market.index.to_numpy(copy=False), arrays, tuple(columns),
                             market.index.dtype, dtypes, source)

    @staticmethod
    def _prefix_view(values, used):
        """Copy extracted arrays into a geometrically sized committed snapshot."""
        capacity = max(16, 1 << max(0, (used - 1).bit_length()))
        index = np.empty(capacity, dtype=values.index.dtype)
        index[:used] = values.index[:used]
        arrays = {}
        for name, current in values.columns.items():
            array = np.empty(capacity, dtype=current.dtype)
            array[:used] = current[:used]
            arrays[name] = array
        source = values.source.copy() if values.source is not None else None
        return _PrefixSnapshot(index, arrays, values.names, used, capacity,
                               values.index_dtype, values.dtypes, source)

    @classmethod
    def _extend_prefix(cls, saved, values, prefix_len):
        """Grow the raw-input snapshot geometrically and append just new rows."""
        if saved is None or saved.used != prefix_len:
            return cls._prefix_view(values, len(values.index))
        index, columns, names, used, capacity, index_dtype, dtypes, source = saved
        needed = len(values.index)
        if needed > capacity:
            new_capacity = capacity
            while new_capacity < needed:
                new_capacity *= 2
            grown_index = np.empty(new_capacity, dtype=index.dtype)
            grown_index[:used] = index[:used]
            index = grown_index
            grown_columns = {}
            for name, old in columns.items():
                grown = np.empty(new_capacity, dtype=old.dtype)
                grown[:used] = old[:used]
                grown_columns[name] = grown
            columns, capacity = grown_columns, new_capacity
        index[used:needed] = values.index[prefix_len:]
        for name in names:
            columns[name][used:needed] = values.columns[name][prefix_len:]
        if values.source is not None:
            source = values.source.copy()
        return _PrefixSnapshot(index, columns, names, needed, capacity, index_dtype, dtypes, source)

    @classmethod
    def _same_prefix(cls, saved, values, prefix_len):
        if saved is None:
            return prefix_len == 0
        index, columns, names, saved_len, capacity, index_dtype, dtypes, source = saved
        if saved_len != prefix_len or len(values.index) < prefix_len:
            return False
        try:
            if index_dtype != values.index_dtype or not cls._array_equal(
                    index[:prefix_len], values.index[:prefix_len]):
                return False
            if names != values.names:
                return False
            for name, previous in columns.items():
                if dtypes[name] != values.dtypes[name]:
                    return False
                if not cls._array_equal(previous[:prefix_len], values.columns[name][:prefix_len]):
                    return False
            if (source is None) != (values.source is None):
                return False
            if source is not None and not source[:prefix_len].equals(values.source[:prefix_len]):
                return False
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _array_equal(left, right):
        if left.dtype.kind == "O" or right.dtype.kind == "O":
            if left.shape != right.shape:
                return False
            try:
                left_missing = pd.isna(left)
                right_missing = pd.isna(right)
                return bool(np.array_equal(left_missing, right_missing) and np.array_equal(
                    left[~left_missing], right[~right_missing]))
            except (TypeError, ValueError):
                return False
        # The common no-NaN path avoids the slower equal_nan machinery while
        # retaining NaN equality for price/volume inputs that contain gaps.
        if left.dtype == right.dtype and np.array_equal(left, right):
            return True
        try:
            return np.array_equal(left, right, equal_nan=True)
        except (TypeError, ValueError):
            return np.array_equal(left, right)

    def _full_rebuild(self, market, reason, *, replay=False):
        if reason != self._last_fallback_reason:
            logging.getLogger(__name__).warning("incremental_bars full rebuild: %s", reason)
        self._last_fallback_reason = reason
        previous_end = self.end
        end = market["time"].iloc[-1] + M1_STEP
        reference = _Engine.__new__(_Engine)
        reference.cost, reference.pip = self.cost, self.pip
        reference._set_market(market, end)
        live_cursor = 0 if previous_end == self.start else self._input_len
        expected_cursor = (int(market["time"].searchsorted(self.start))
                           if previous_end == self.start else self._input_len)
        reference.cursor = expected_cursor
        next_round = self._audit_advances + (0 if replay else 1)
        audit_due = bool(not replay and self.audit_every and
                         (self._audit_on_next_advance or next_round % self.audit_every == 0))
        # Check the live cursor before replacing market state. This catches a
        # corrupt incremental executor even when this round also needs fallback.
        if audit_due and self.cursor != live_cursor:
            self._audit_failed = True
            raise IncrementalAuditError("input cursor differs before full rebuild")
        decisions = self._decisions(reference.gate, self.tf, previous_end, end, self.start)
        self.end, self.cursor, self.gate = reference.end, reference.cursor, reference.gate
        self.t = reference.t
        for col, attr in PRICE_ATTRS.items():
            setattr(self, attr, getattr(reference, attr))
        if audit_due:
            try:
                self._audit(market, end, previous_end, decisions, self._input_len)
            except IncrementalAuditError:
                self._audit_failed = True
                raise
        self._process(decisions)
        self.n_decisions += len(decisions)
        self._input_len = len(market)
        if len(market):
            self._last_input_rows = self._prefix_view(self._prefix_values(market), len(market))
        self._needs_seed = True
        if not replay:
            self._audit_advances += 1
            self._audit_on_next_advance = False

    @staticmethod
    def _decisions(gate, timeframe, previous_end, end, start):
        closes = gate._closes(timeframe)
        mask = ((closes["open_time"] >= start) & (closes["close_time"] > previous_end)
                & (closes["close_time"] <= end))
        return closes.loc[mask, "close_time"].astype("int64").to_numpy()

    def _seed_incremental(self, market, normalized, prefix_len):
        # Rebuild the previous canonical prefix, discarding stale sort or
        # deduplication inherited from the prior Gate.
        normalized = normalized.iloc[:prefix_len]
        market = market.iloc[:prefix_len]
        reference_now = self.gate._now
        gate = _IncrementalGate(normalized.iloc[:0].copy())
        if not gate.append(normalized):
            raise IncrementalAuditError("could not seed incremental M1 dtype state")
        gate._now = reference_now
        self.gate = gate
        self._capacity = self._used = 0
        self._columns = {}
        n = len(normalized)
        self._reserve(n)
        self._append_arrays(normalized)
        self.t = self._columns["t"][:self._used]
        for col, attr in PRICE_ATTRS.items():
            setattr(self, attr, self._columns[col][:self._used])
        self._input_len = len(market)
        self._needs_seed = False

    def _reserve(self, needed):
        if needed <= self._capacity:
            return
        cap = max(16, self._capacity)
        while cap < needed:
            cap *= 2
        for name, arr in list(self._columns.items()):
            new = np.empty(cap, dtype=arr.dtype)
            new[:self._used] = arr[:self._used]
            self._columns[name] = new
        self._capacity = cap

    def _append_arrays(self, df):
        n = len(df)
        self._reserve(self._used + n)
        data = {"t": df["time"].to_numpy("datetime64[ns]").view("int64")}
        data.update({c: df[c].to_numpy("float64") for c in PX})
        for name, values in data.items():
            if name not in self._columns:
                self._columns[name] = np.empty(self._capacity, dtype=values.dtype)
            self._columns[name][self._used:self._used+n] = values
        self._used += n

    def advance(self, market: pd.DataFrame, *, replay=False):
        if getattr(self, "_audit_failed", False):
            raise IncrementalAuditError("engine is latched after a prior audit failure")
        if market.empty:
            raise IncrementalAuditError("market is empty")
        if "time" not in market:
            raise IncrementalAuditError("market is missing time")
        if len(market) < self._input_len:
            raise IncrementalAuditError("input prefix shrank below the execution cursor")
        self._sync_outage(market)          # 斷網旗標（只掃新增列）；判據在 ForwardExecution._decide
        if len(market) == self._input_len:
            end = market["time"].iloc[-1] + M1_STEP
            if pd.isna(end):
                raise ValueError("影子行情時間不能為 NaT")
            if end <= self.end:
                raise ValueError("影子行情必須推進")
            prefix_values = self._prefix_values(market)
            prefix_ok = self._same_prefix(self._last_input_rows, prefix_values, self._input_len)
            self._full_rebuild(market, "input length unchanged" if prefix_ok else
                               "previous input tail changed", replay=replay)
            return
        raw = market.iloc[self._input_len:]
        if "time" not in raw or raw.empty:
            raise IncrementalAuditError("missing appended time rows")
        new_end = raw["time"].iloc[-1] + M1_STEP
        previous_end = self.end
        if pd.isna(new_end):
            raise ValueError("影子行情時間不能為 NaT")
        if new_end <= previous_end:
            raise ValueError("影子行情必須推進")
        # Verify the complete committed prefix and full time/index order before append.
        prefix_values = self._prefix_values(market)
        time_ns = market["time"].to_numpy(dtype="datetime64[ns]").view("int64")
        ordered = bool((len(time_ns) < 2 or np.all(time_ns[1:] > time_ns[:-1]))
                       and np.all(time_ns != np.iinfo(np.int64).min))
        prefix_ok = self._same_prefix(self._last_input_rows, prefix_values, self._input_len)
        index_ok = market.index.is_monotonic_increasing and not market.index.has_duplicates
        if not ordered or not prefix_ok or not index_ok:
            reason = ("previous input tail changed" if not prefix_ok else
                      "input time ordering changed" if not ordered else "input index ordering changed")
            self._full_rebuild(market, reason, replay=replay)
            return
        prior_size = self._input_len
        if self._needs_seed:
            normalized_full = self.cost.apply(market, self.pip)
            normalized = normalized_full.iloc[prior_size:]
            self._seed_incremental(market, normalized_full, prior_size)
        else:
            normalized = self.cost.apply(raw, self.pip)
        if not hasattr(self, "gate"):
            self.gate = _IncrementalGate(normalized.iloc[:0].copy())
        if not self.gate.append(normalized):
            self._full_rebuild(market, "normalized M1 column dtype changed", replay=replay)
            return
        self._append_arrays(normalized)
        self._input_len = len(market)
        self._last_input_rows = self._extend_prefix(self._last_input_rows, prefix_values, prior_size)

        self.gate._now = None
        self.end = new_end
        self.t = self._columns["t"][:self._used]
        for col, attr in PRICE_ATTRS.items():
            setattr(self, attr, self._columns[col][:self._used])
        if previous_end == self.start:
            self.cursor = int(np.searchsorted(self.t, self.start.value, side="left"))
        decisions = self.gate.close_window(self.tf, previous_end, new_end, self.start)
        if not replay:
            self._audit_advances += 1
            if self.audit_every and (self._audit_on_next_advance
                                     or self._audit_advances % self.audit_every == 0):
                try:
                    self._audit(market, new_end, previous_end, decisions, prior_size)
                except IncrementalAuditError:
                    self._audit_failed = True
                    raise
                self._audit_on_next_advance = False
        self._process(decisions)
        self.n_decisions += len(decisions)
        self._last_fallback_reason = None

    def _audit(self, market, end, previous_end, decisions, prior_size):
        """Compare the fresh reference market before strategy calls or fills occur."""
        try:
            reference = _Engine.__new__(_Engine)
            reference.cost, reference.pip = self.cost, self.pip
            reference._set_market(market, end)
            arrays = {"t": (self.t, reference.t)}
            arrays.update({price: (getattr(self, attr), getattr(reference, attr))
                           for price, attr in PRICE_ATTRS.items()})
            for key, (actual, expected) in arrays.items():
                if not _bit_equal(actual, expected):
                    raise IncrementalAuditError(f"{key} arrays differ")
            expected_cursor = (int(market["time"].searchsorted(self.start)) if previous_end == self.start
                               else prior_size)
            if expected_cursor != self.cursor:
                raise IncrementalAuditError("input cursor differs")
            expected_decisions = self._decisions(reference.gate, self.tf, previous_end, end, self.start)
            if not np.array_equal(decisions, expected_decisions):
                raise IncrementalAuditError("decision timestamps differ")
            timeframes = set(getattr(self.gate, "_buffers", {})) | {"M1", self.tf}
            for tf in timeframes:
                actual_table, actual_close_ns = self.gate._table(tf)
                expected_table, expected_close_ns = reference.gate._table(tf)
                if not _frame_bit_equal(actual_table, expected_table):
                    raise IncrementalAuditError(f"{tf} bars differ")
                if not _bit_equal(actual_close_ns, expected_close_ns):
                    raise IncrementalAuditError(f"{tf} close timestamps differ")
                expected_open_ns = expected_table["open_time"].to_numpy("datetime64[ns]").view("int64")
                if hasattr(self.gate, "_open_ns"):
                    actual_open_ns = self.gate._open_ns[tf][:self.gate._close_used[tf]]
                else:
                    actual_open_ns = actual_table["open_time"].to_numpy("datetime64[ns]").view("int64")
                if not _bit_equal(actual_open_ns, expected_open_ns):
                    raise IncrementalAuditError(f"{tf} open timestamps differ")
        except IncrementalAuditError:
            raise
        except Exception as exc:
            raise IncrementalAuditError(f"reference audit failed: {exc}") from exc
