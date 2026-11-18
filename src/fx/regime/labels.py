"""Vectorized causal price-only regime labeling for M1 and M15 bars."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..data.resample import resample
from ..backtest.gate import m1_as_bars

LABEL_COLUMNS = ["open_time", "close_time", "source", "mid_close", "trend_efficiency",
                 "trend_threshold", "realized_volatility", "volatility_threshold",
                 "trend_state", "volatility_state", "quadrant", "session", "gap_since_previous_valid_bar",
                 "quality_reason"]


def session_category(close_time) -> str:
    """Fixed UTC half-open session partition, independent of DST."""
    ts = pd.Timestamp(close_time)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    minute = ts.hour * 60 + ts.minute
    if minute < 7 * 60:
        return "asia_only"
    if minute < 9 * 60:
        return "asia_europe_overlap"
    if minute < 13 * 60:
        return "europe_only"
    if minute < 16 * 60:
        return "europe_united_states_overlap"
    if minute < 22 * 60:
        return "united_states_only"
    return "off_session"


def _utc(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _prepare_m1(m1: pd.DataFrame, dataset_source_id: str | None) -> pd.DataFrame:
    required = {"time", "bid_close", "ask_close"}
    missing = required - set(m1.columns)
    if missing:
        raise ValueError(f"M1 input missing columns: {sorted(missing)}")
    df = m1.copy()
    df["time"] = pd.to_datetime(df["time"], utc=True)
    if df["time"].isna().any():
        raise ValueError("M1 timestamps must not be NaT")
    if df["time"].duplicated().any():
        raise ValueError("duplicate M1 timestamp; refusing regime labeling")
    if ((df["time"].dt.second != 0) | (df["time"].dt.microsecond != 0) |
            (df["time"].dt.nanosecond != 0)).any():
        raise ValueError("M1 timestamps must align to exact minute opens")
    df = df.sort_values("time", kind="stable").reset_index(drop=True)
    if "source" not in df.columns:
        if not dataset_source_id:
            raise ValueError("source column missing; a stable import-manifest dataset_source_id is required")
        df["source"] = dataset_source_id
    else:
        src = df["source"].astype("string").fillna("").str.strip()
        missing_source = src.eq("")
        if missing_source.any():
            if not dataset_source_id:
                raise ValueError("source has blank values; a stable import-manifest dataset_source_id is required")
            src.loc[missing_source] = dataset_source_id
        df["source"] = src.astype(str)
    return df


def _bars_from_m1(m1: pd.DataFrame, timeframe: str, dataset_source_id: str | None) -> pd.DataFrame:
    df = _prepare_m1(m1, dataset_source_id)
    bid = pd.to_numeric(df["bid_close"], errors="coerce")
    ask = pd.to_numeric(df["ask_close"], errors="coerce")
    raw_mid = (bid + ask) / 2
    raw_valid_price = np.isfinite(raw_mid.to_numpy(dtype=float)) & (raw_mid.to_numpy(dtype=float) > 0)
    if timeframe == "M1":
        bars = m1_as_bars(df)
        bars["_complete"] = True
        bars["_has_invalid_m1_price"] = ~raw_valid_price
        return bars
    if timeframe != "M15":
        raise ValueError(f"unsupported regime timeframe {timeframe!r}; configured values are M1 and M15")
    bars = resample(df, timeframe)
    # resample intentionally emits any non-empty bucket; reject unfinished buckets here.
    bucket = df["time"].dt.floor("15min")
    counts = bucket.value_counts(sort=False)
    bars["_m1_count"] = bars["open_time"].map(counts).fillna(0).astype("int16")
    bars["_complete"] = bars["_m1_count"].eq(15)
    invalid_count = pd.Series((~raw_valid_price).astype("int8"), index=bucket.index).groupby(bucket).sum()
    bars["_has_invalid_m1_price"] = bars["open_time"].map(invalid_count).fillna(0).gt(0)
    return bars


def _session_array(close_times: pd.Series) -> np.ndarray:
    utc = pd.to_datetime(close_times, utc=True)
    minute = utc.dt.hour.to_numpy(dtype=np.int16) * 60 + utc.dt.minute.to_numpy(dtype=np.int16)
    return np.select([minute < 420, minute < 540, minute < 780, minute < 960, minute < 1320],
                     ["asia_only", "asia_europe_overlap", "europe_only",
                      "europe_united_states_overlap", "united_states_only"], default="off_session")


def _feature_segment(indices: np.ndarray, mid: np.ndarray, *,
                     lookback: int, history: int, minimum_prior: int, quantile: float,
                     trend_out: np.ndarray, trend_threshold_out: np.ndarray,
                     vol_out: np.ndarray, vol_threshold_out: np.ndarray) -> None:
    """Compute one contiguous source/price-valid segment, compacting incomplete bars."""
    if len(indices) <= lookback:
        return
    close = pd.Series(mid[indices], dtype="float64")
    log_close = np.log(close)
    ret = log_close.diff()
    abs_ret = ret.abs()
    path = abs_ret.rolling(lookback, min_periods=lookback).sum()
    net = log_close.diff(lookback).abs()
    efficiency = net / path
    efficiency = efficiency.where(path.ne(0), 0.0)
    realized_vol = ret.rolling(lookback, min_periods=lookback).std(ddof=0)
    trend_threshold = efficiency.rolling(history, min_periods=minimum_prior).quantile(quantile, interpolation="linear").shift(1)
    vol_threshold = realized_vol.rolling(history, min_periods=minimum_prior).quantile(quantile, interpolation="linear").shift(1)
    trend_out[indices] = efficiency.to_numpy(dtype=float, na_value=np.nan)
    trend_threshold_out[indices] = trend_threshold.to_numpy(dtype=float, na_value=np.nan)
    vol_out[indices] = realized_vol.to_numpy(dtype=float, na_value=np.nan)
    vol_threshold_out[indices] = vol_threshold.to_numpy(dtype=float, na_value=np.nan)


def build_labels(m1: pd.DataFrame, timeframe: str, *, config: dict,
                 dataset_source_id: str | None = None) -> pd.DataFrame:
    """Build deterministic labels from M1 input; pure and safe to call with synthetic data.

    The caller supplies only pre-start warmup plus target-interval M1 rows. Rows closing at
    `end_exclusive` are excluded, even when the input M1 open time is one minute earlier.
    This function does not check `enabled`, allowing isolated synthetic tests; write services do.
    """
    if timeframe not in config["scope"]["timeframes"]:
        raise ValueError(f"timeframe {timeframe!r} is not permitted by regime config")
    bars = _bars_from_m1(m1, timeframe, dataset_source_id)
    if bars.empty:
        return pd.DataFrame(columns=LABEL_COLUMNS)
    start = _utc(config["scope"]["label_interval"]["start"])
    end = _utc(config["scope"]["label_interval"]["end_exclusive"])
    bars["open_time"] = pd.to_datetime(bars["open_time"], utc=True)
    bars["close_time"] = pd.to_datetime(bars["close_time"], utc=True)
    # Keep enough pre-start bars for the largest feature plus threshold history, but no output.
    warm_n = int(config["scope"]["warmup"]["target_bars_before_start"])
    pre = bars.loc[bars["close_time"] < start]
    warm = pre.tail(warm_n)
    target = bars.loc[(bars["close_time"] >= start) & (bars["close_time"] < end)]
    work = pd.concat([warm, target], ignore_index=True)
    if work.empty:
        return pd.DataFrame(columns=LABEL_COLUMNS)

    source = work["source"].astype(str).to_numpy()
    mixed = source == "mixed"
    bid = pd.to_numeric(work["bid_close"], errors="coerce").to_numpy(dtype=float)
    ask = pd.to_numeric(work["ask_close"], errors="coerce").to_numpy(dtype=float)
    mid = (bid + ask) / 2.0
    valid_price = np.isfinite(mid) & (mid > 0) & ~work["_has_invalid_m1_price"].to_numpy(dtype=bool)
    complete = work["_complete"].to_numpy(dtype=bool)
    valid_observation = complete & valid_price & ~mixed
    source_change = np.zeros(len(work), dtype=bool)
    if len(work) > 1:
        source_change[1:] = source[1:] != source[:-1]
    reset_event = (~valid_price) | mixed | source_change
    segment = np.cumsum(reset_event, dtype=np.int64)

    trend = np.full(len(work), np.nan, dtype=np.float64)
    trend_threshold = np.full(len(work), np.nan, dtype=np.float64)
    vol = np.full(len(work), np.nan, dtype=np.float64)
    vol_threshold = np.full(len(work), np.nan, dtype=np.float64)
    # A source-change row is retained as the first price anchor, but has no prior same-source return.
    starts = np.r_[0, np.flatnonzero(np.diff(segment)) + 1]
    stops = np.r_[starts[1:], len(work)]
    feat = config["features"]
    thresh = config["thresholds"]
    for a, b in zip(starts, stops):
        local = np.arange(a, b, dtype=np.int64)
        idx = local[valid_observation[a:b]]
        if len(idx):
            _feature_segment(idx, mid,
                             lookback=int(feat["lookback_bars"]), history=int(thresh["history_bars"]),
                             minimum_prior=int(thresh["minimum_prior_values"]), quantile=float(thresh["quantile"]),
                             trend_out=trend, trend_threshold_out=trend_threshold,
                             vol_out=vol, vol_threshold_out=vol_threshold)

    # Pandas can preserve a non-nanosecond resolution (for example us); gap
    # comparisons use nanoseconds explicitly so Timedelta.value has matching units.
    dt = pd.DatetimeIndex(pd.to_datetime(work["close_time"], utc=True)).as_unit("ns")
    step = pd.Timedelta(minutes=1 if timeframe == "M1" else 15).value
    gap = np.zeros(len(work), dtype=bool)
    valid_ix = np.flatnonzero(valid_observation)
    if len(valid_ix) > 1:
        prev_diff = dt.asi8[valid_ix[1:]] - dt.asi8[valid_ix[:-1]]
        gap[valid_ix[1:]] = prev_diff > step

    insufficient = valid_observation & (~np.isfinite(trend_threshold) | ~np.isfinite(vol_threshold))
    reason = np.select(
        [mixed, source_change, ~valid_price, ~complete, gap, insufficient],
        ["mixed_source", "source_change", "invalid_price", "incomplete_resampled_bar",
         "gap_since_previous_valid_bar", "insufficient_history"], default="ok")

    trend_state = np.full(len(work), None, dtype=object)
    vol_state = np.full(len(work), None, dtype=object)
    quadrant = np.full(len(work), None, dtype=object)
    ready = valid_observation & np.isfinite(trend) & np.isfinite(vol) & np.isfinite(trend_threshold) & np.isfinite(vol_threshold)
    strong = ready & (trend > trend_threshold)
    high = ready & (vol > vol_threshold)
    trend_state[ready] = np.where(strong[ready], "strong", "weak")
    vol_state[ready] = np.where(high[ready], "high", "low")
    quadrant[ready] = (np.where(strong[ready], "trend_strong_volatility_", "trend_weak_volatility_") +
                       np.where(high[ready], "high", "low"))
    result = work.copy()
    result["mid_close"] = mid
    result["trend_efficiency"] = trend
    result["trend_threshold"] = trend_threshold
    result["realized_volatility"] = vol
    result["volatility_threshold"] = vol_threshold
    result["trend_state"] = trend_state
    result["volatility_state"] = vol_state
    result["quadrant"] = quadrant
    result["session"] = _session_array(result["close_time"])
    result["gap_since_previous_valid_bar"] = gap
    result["quality_reason"] = reason
    result = result.loc[(result["close_time"] >= start) & (result["close_time"] < end), LABEL_COLUMNS]
    return result.sort_values("close_time", kind="stable").reset_index(drop=True)
