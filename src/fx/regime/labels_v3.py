"""Preregistered v3 H4 OLS labels and v2-compatible projections."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..data.resample import bucket_bounds, resample
from . import labels_v2 as v2
from .calendar_v3 import completeness, expected_open_minutes

LABEL_COLUMNS = v2.LABEL_COLUMNS
_TREND_Q = "trend_strong_volatility_"


def _ols_abs_t(values: np.ndarray) -> float:
    y = np.log(np.asarray(values, dtype=np.float64))
    n = len(y)
    if n != 120 or not np.isfinite(y).all():
        return np.nan
    x = np.arange(120, dtype=np.float64)
    xc = x - x.mean()
    yc = y - y.mean()
    sxx = float(xc @ xc)
    if not np.isfinite(sxx) or sxx <= 0:
        return np.nan
    beta = float(xc @ yc / sxx)
    residual = yc - beta * xc
    sse = float(residual @ residual)
    if not np.isfinite(sse) or sse <= 0:
        return np.nan
    se = float(np.sqrt((sse / 118.0) / sxx))
    if not np.isfinite(se) or se <= 0:
        return np.nan
    value = abs(beta / se)
    return value if np.isfinite(value) else np.nan


def _quantile_prior(values: list[float], history: int, minimum: int, q: float) -> float:
    prior = np.asarray(values[-history:], dtype=float)
    prior = prior[np.isfinite(prior)]
    if len(prior) < minimum:
        return np.nan
    return float(np.quantile(prior, q, method="linear"))


def _calendar_rows(df: pd.DataFrame, symbol: str, config: dict) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()
    t = pd.to_datetime(df.time, utc=True)
    opens, closes = bucket_bounds(t, "H4")
    observed = resample(df, "H4")
    observed["open_time"] = pd.to_datetime(observed.open_time, utc=True)
    observed["close_time"] = pd.to_datetime(observed.close_time, utc=True)
    first, last = opens.min(), closes.max()
    # Build the canonical four-hour NY trading grid across the observed span.
    start_local = first.tz_convert("America/New_York").tz_localize(None)
    end_local = last.tz_convert("America/New_York").tz_localize(None)
    first_day = (start_local - pd.Timedelta(hours=17)).floor("D")
    last_day = (end_local - pd.Timedelta(hours=17)).floor("D") + pd.Timedelta(days=1)
    grid = []
    for date in pd.date_range(first_day, last_day, freq="D"):
        local_open = date + pd.Timedelta(hours=17)
        local_next = date + pd.Timedelta(days=1, hours=17)
        day_open = local_open.tz_localize("America/New_York").tz_convert("UTC")
        day_close = local_next.tz_localize("America/New_York").tz_convert("UTC")
        cursor = day_open
        while cursor < day_close:
            nxt = min(cursor + pd.Timedelta(hours=4), day_close)
            if nxt > first and cursor < last:
                grid.append((cursor, nxt))
            cursor = nxt
    g = pd.DataFrame(grid, columns=["open_time", "close_time"])
    if g.empty:
        return observed
    out = g.merge(observed, on=["open_time", "close_time"], how="left")
    raw_time = pd.DataFrame({"time": t, "source": df.source.to_numpy(),
                             "valid": df._valid_price.to_numpy(bool), "segment": df._segment.to_numpy(),
                             "source_change": df._source_change.to_numpy(bool), "mixed": df._mixed.to_numpy(bool)})
    raw_o, raw_c = bucket_bounds(raw_time.time, "H4")
    raw_time["open_time"], raw_time["close_time"] = raw_o.to_numpy(), raw_c.to_numpy()
    grouped = raw_time.groupby(["open_time", "close_time"], sort=True)
    attrs = grouped.agg(source_meta=("source", "last"), segment=("segment", "last"),
                        source_change=("source_change", "any"), mixed=("mixed", "any"), bad=("valid", lambda x: not bool(x.all())))
    attrs["mixed"] = attrs["mixed"] | (grouped.source.nunique() > 1)
    attrs.index = pd.MultiIndex.from_arrays([pd.to_datetime(attrs.index.get_level_values(0), utc=True),
                                             pd.to_datetime(attrs.index.get_level_values(1), utc=True)], names=["open_time", "close_time"])
    out = out.set_index(["open_time", "close_time"]).join(attrs, how="left").reset_index()
    is_mixed = out.mixed.fillna(False).astype(bool)
    out["source"] = out.source.where(out.source.eq("mixed"), out.source.combine_first(out.source_meta)).ffill().bfill()
    out.loc[is_mixed, "source"] = "mixed"
    out["segment"] = out.segment.ffill().bfill().fillna(0).astype("int64")
    out["source_change"] = out.source_change.fillna(False).astype(bool)
    out["mixed"] = out.mixed.fillna(False).astype(bool)
    out["bad"] = out.bad.fillna(False).astype(bool)
    out["mid_close"] = (pd.to_numeric(out.bid_close, errors="coerce") + pd.to_numeric(out.ask_close, errors="coerce")) / 2
    times_ns = t.astype("int64").to_numpy()
    details = []
    for row in out.itertuples():
        lo = np.searchsorted(times_ns, pd.Timestamp(row.open_time).value, side="left")
        hi = np.searchsorted(times_ns, pd.Timestamp(row.close_time).value, side="left")
        schedule_source = "mixed" if bool(row.mixed) else row.source
        details.append(completeness(row.open_time, row.close_time, t.iloc[lo:hi], symbol, schedule_source, config))
    comp = pd.DataFrame(details, index=out.index)
    for col in comp:
        out[col] = comp[col]
    out["complete"] = out.complete.astype(bool)
    # Effective H4 observations require at least one scheduled minute and valid OHLC/source.
    out["_feature_valid"] = (out.expected_open_minutes.gt(0) & out.complete & ~out.bad & ~out.mixed &
                                 np.isfinite(out.mid_close) & out.mid_close.gt(0) & out.mid_close.notna())
    out["valid_observation"] = out._feature_valid & ~out.source_change
    out["source_segment_id"] = out.segment.astype("int64")
    out["segment_id"] = out.source_segment_id
    return out


def _make_features(bars: pd.DataFrame, config: dict, mode: str) -> pd.DataFrame:
    tr = config["thresholds"]
    feat = config["features"]
    n = len(bars)
    trend = np.full(n, np.nan); tq = trend.copy(); vol = trend.copy(); vq = trend.copy()
    valid = bars._feature_valid.to_numpy(bool)
    segs = bars.segment_id.to_numpy()
    for seg in pd.unique(segs[valid]):
        ix = np.flatnonzero(valid & (segs == seg))
        closes = bars.mid_close.to_numpy(float)[ix]
        tr_hist: list[float] = []
        log_close: list[float] = []
        returns_series = pd.Series(np.log(closes), dtype="float64").diff()
        vol_series = returns_series.rolling(int(feat["lookback_bars"]), min_periods=int(feat["lookback_bars"])).std(ddof=0)
        vol_threshold_series = vol_series.rolling(int(tr["history_bars"]), min_periods=int(tr["minimum_prior_values"])).quantile(float(tr["quantile"]), interpolation="linear").shift(1)
        vol[ix] = vol_series.to_numpy(dtype=float, na_value=np.nan)
        vq[ix] = vol_threshold_series.to_numpy(dtype=float, na_value=np.nan)
        for j, (idx, close) in enumerate(zip(ix, closes)):
            lp = float(np.log(close)); log_close.append(lp)
            if mode != "v-final" and len(log_close) >= 120:
                trend[idx] = _ols_abs_t(closes[max(0, j - 119):j + 1])
            tq[idx] = _quantile_prior(tr_hist, int(tr["history_bars"]), int(tr["minimum_prior_values"]), float(tr["quantile"]))
            if np.isfinite(trend[idx]): tr_hist.append(float(trend[idx]))
    bars["trend_efficiency"] = trend
    bars["trend_threshold"] = tq
    bars["realized_volatility"] = vol
    bars["volatility_threshold"] = vq
    ready_vol = bars.valid_observation.to_numpy(bool) & np.isfinite(vol) & np.isfinite(vq)
    ready = ready_vol & (mode == "v-final" or (np.isfinite(trend) & np.isfinite(tq)))
    ts = np.full(n, None, object); vs = np.full(n, None, object); quadrant = np.full(n, None, object)
    high = ready_vol & (vol > vq)
    vs[ready_vol] = np.where(high[ready_vol], "high", "low")
    if mode == "v-final":
        quadrant[ready_vol] = np.where(high[ready_vol], "volatility_high", "volatility_low")
    else:
        strong = ready & (trend > tq)
        ts[ready] = np.where(strong[ready], "strong", "weak")
        quadrant[ready] = np.where(strong[ready], _TREND_Q, "trend_weak_volatility_") + np.where(high[ready], "high", "low")
    bars["trend_state"], bars["volatility_state"], bars["quadrant"] = ts, vs, quadrant
    return bars


def build_context(m1: pd.DataFrame, config: dict, dataset_source_id: str | None = None,
                  symbol: str = "EURUSD", mode: str = "v3") -> pd.DataFrame:
    """Build H4 context; mode='v-final' omits trend computation entirely."""
    if mode not in {"v3", "v-final"}:
        raise ValueError("mode must be 'v3' or 'v-final'")
    v2._scope(config)
    if symbol not in config["calendar"]["sessions"]:
        raise ValueError(f"unsupported v3 symbol: {symbol}")
    df = v2._prepare(m1, dataset_source_id)
    start, end = v2._scope(config)
    df = df.loc[(df.time >= start) & (df.time < end)].reset_index(drop=True)
    bars = _calendar_rows(df, symbol, config)
    if bars.empty:
        return pd.DataFrame(columns=["open_time", "close_time", "mid_close", "trend_efficiency", "trend_threshold",
            "realized_volatility", "volatility_threshold", "trend_state", "volatility_state", "quadrant", "session",
            "source", "segment_id", "source_segment_id", "complete", "valid_observation", "quality_reason",
            "expected_open_minutes", "missing_open_minutes", "missing_open_fraction", "off_schedule_count"])
    bars = _make_features(bars, config, mode)
    source_change = bars.source_change.to_numpy(bool)
    for col in ("trend_efficiency", "trend_threshold", "realized_volatility", "volatility_threshold"):
        bars.loc[source_change, col] = np.nan
    bars["session"] = v2._session_array(bars.close_time)
    bars["gap_since_previous_valid_bar"] = False
    reasons = np.select([bars.mixed, bars.source_change, bars.bad, bars.expected_open_minutes.eq(0),
                         bars.missing_open_minutes.gt(0), ~bars.valid_observation,
                         bars.quadrant.isna()],
                        ["mixed_source", "source_change", "invalid_price", "scheduled_closed",
                         "scheduled_minute_missing", "incomplete_resampled_bar", "insufficient_history"], default="ok")
    bars["quality_reason"] = reasons
    bars["gap_since_previous_valid_bar"] = False
    observed_ix = np.flatnonzero(bars.valid_observation.to_numpy(bool))
    for prev, cur in zip(observed_ix[:-1], observed_ix[1:]):
        if bars.segment_id.iloc[cur] == bars.segment_id.iloc[prev] and bars.close_time.iloc[cur] - bars.close_time.iloc[prev] > pd.Timedelta(hours=4):
            bars.loc[cur, "gap_since_previous_valid_bar"] = True
    bars.loc[bars.gap_since_previous_valid_bar & bars.quality_reason.eq("ok"), "quality_reason"] = "gap_since_previous_valid_bar"
    latest = df.time.max() + pd.Timedelta(minutes=1) if not df.empty else start
    bars = bars.loc[(bars.close_time <= latest) & (bars.close_time < end) & (bars.close_time >= start)]
    bars["trend_abs_t"] = bars.trend_efficiency
    keep = ["open_time", "close_time", "mid_close", "trend_efficiency", "trend_abs_t", "trend_threshold",
            "realized_volatility", "volatility_threshold", "trend_state", "volatility_state", "quadrant", "session",
            "source", "segment_id", "source_segment_id", "complete", "valid_observation",
            "gap_since_previous_valid_bar", "quality_reason", "expected_open_minutes", "missing_open_minutes",
            "missing_open_fraction", "off_schedule_count"]
    return bars[keep].reset_index(drop=True)


def build_labels(m1: pd.DataFrame, timeframe: str, config: dict, dataset_source_id: str | None = None,
                 context: pd.DataFrame | None = None, symbol: str = "EURUSD", mode: str = "v3") -> pd.DataFrame:
    """Project the latest completed H4 row backward using v2 age/source guards."""
    if mode not in {"v3", "v-final"}:
        raise ValueError("mode must be 'v3' or 'v-final'")
    if timeframe not in {"M1", "M15"}:
        raise ValueError("timeframe must be M1 or M15")
    # Reuse v2 projection behavior, then map v-final dimensions if requested.
    ctx = build_context(m1, config, dataset_source_id, symbol, mode) if context is None else context.copy()
    labels = v2.build_labels(m1, timeframe, config, dataset_source_id, context=ctx)
    if mode == "v-final" and not labels.empty:
        labels["trend_state"] = None
        labels["trend_efficiency"] = np.nan
        labels["trend_threshold"] = np.nan
        labels["quadrant"] = labels.volatility_state.map({"high": "volatility_high", "low": "volatility_low"})
    return labels
