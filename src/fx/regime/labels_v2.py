"""Causal H4 regime context and M1/M15 projections for preregistered v2."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from zoneinfo import TZPATH, ZoneInfo

import numpy as np
import pandas as pd

from ..data.resample import resample

LABEL_COLUMNS = [
    "open_time", "close_time", "source", "mid_close", "trend_efficiency",
    "trend_threshold", "realized_volatility", "volatility_threshold",
    "trend_state", "volatility_state", "quadrant", "session",
    "context_close_time", "context_age", "segment_id", "context_segment_id",
    "gap_since_previous_valid_bar", "quality_reason",
]
_NY = "America/New_York"


def _utc(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.as_unit("ns")


def tzdb_fingerprint() -> str:
    """Hash the three zone files used for sessions (or a stable fallback marker)."""
    digest = sha256()
    for key in ("Asia/Tokyo", "Europe/London", "America/New_York"):
        digest.update(key.encode())
        found = False
        for root in TZPATH:
            path = Path(root) / key
            if path.is_file():
                digest.update(path.read_bytes())
                found = True
                break
        if not found:
            # ZoneInfo has already validated the key. This marks environments where
            # zone data is supplied by the Python tzdata package instead of TZPATH.
            ZoneInfo(key)
            try:
                import importlib.metadata as metadata
                marker = metadata.version("tzdata")
            except metadata.PackageNotFoundError:
                marker = "system-zoneinfo-unlocated"
            digest.update(marker.encode())
    return digest.hexdigest()


def session_category(close_time) -> str:
    """Mutually exclusive local-wall-time session bucket, DST-aware for London/NY."""
    ts = _utc(close_time)
    local = {zone: ts.tz_convert(zone) for zone in ("Asia/Tokyo", "Europe/London", _NY)}
    active = {}
    for key, zone in (("asia", "Asia/Tokyo"), ("europe", "Europe/London"), ("us", _NY)):
        minute = local[zone].hour * 60 + local[zone].minute
        active[key] = 9 * 60 <= minute < 18 * 60 if key == "asia" else 8 * 60 <= minute < 17 * 60
    asia, europe, us = active["asia"], active["europe"], active["us"]
    if asia and europe:
        return "asia_europe_overlap"
    if europe and us:
        return "europe_united_states_overlap"
    if asia:
        return "asia_only"
    if europe:
        return "europe_only"
    if us:
        return "united_states_only"
    return "off_session"


def _session_array(close_times: pd.Series) -> np.ndarray:
    utc = pd.to_datetime(close_times, utc=True)
    windows = {}
    for key, zone in (("asia", "Asia/Tokyo"), ("europe", "Europe/London"), ("us", _NY)):
        local = utc.dt.tz_convert(zone)
        minute = local.dt.hour.to_numpy() * 60 + local.dt.minute.to_numpy()
        lo, hi = (540, 1080) if key == "asia" else (480, 1020)
        windows[key] = (minute >= lo) & (minute < hi)
    a, e, u = windows["asia"], windows["europe"], windows["us"]
    return np.select([a & e, e & u, a, e, u],
                     ["asia_europe_overlap", "europe_united_states_overlap", "asia_only", "europe_only",
                      "united_states_only"], default="off_session")


def _prepare(m1: pd.DataFrame, dataset_source_id: str | None) -> pd.DataFrame:
    required = {"time", "bid_close", "ask_close"}
    missing = required - set(m1.columns)
    if missing:
        raise ValueError(f"M1 input missing columns: {sorted(missing)}")
    df = m1.copy()
    df["time"] = pd.to_datetime(df["time"], utc=True).dt.as_unit("ns")
    if df["time"].isna().any():
        raise ValueError("M1 timestamps must not be NaT")
    if df["time"].duplicated().any():
        raise ValueError("duplicate M1 timestamp; refusing regime labeling")
    if ((df.time.dt.second != 0) | (df.time.dt.microsecond != 0) | (df.time.dt.nanosecond != 0)).any():
        raise ValueError("M1 timestamps must align to exact minute opens")
    df = df.sort_values("time", kind="stable").reset_index(drop=True)
    years = set(df.time.dt.year.unique())
    if not years.issubset(set(range(2015, 2021))):
        raise ValueError("v2 accepts only input rows from 2015 through 2020")
    if "source" not in df:
        if not dataset_source_id:
            raise ValueError("source column missing; a stable dataset_source_id is required")
        df["source"] = str(dataset_source_id)
    src = df.source.astype("string").fillna("").str.strip()
    blank = src.eq("")
    if blank.any():
        if not dataset_source_id:
            raise ValueError("source has blank values; a stable dataset_source_id is required")
        src.loc[blank] = str(dataset_source_id)
    df["source"] = src.astype(str)
    bid = pd.to_numeric(df.bid_close, errors="coerce").to_numpy(float)
    ask = pd.to_numeric(df.ask_close, errors="coerce").to_numpy(float)
    df["_mid"] = (bid + ask) / 2
    df["_valid_price"] = np.isfinite(df._mid.to_numpy(float)) & (df._mid.to_numpy(float) > 0)
    source = df.source.to_numpy(str)
    change = np.zeros(len(df), dtype=bool)
    if len(df) > 1:
        change[1:] = source[1:] != source[:-1]
    mixed = source == "mixed"
    reset = (~df._valid_price.to_numpy(bool)) | mixed | change
    df["_segment"] = np.cumsum(reset, dtype=np.int64)
    df["_source_change"] = change
    df["_mixed"] = mixed
    return df


def _scope(config: dict) -> tuple[pd.Timestamp, pd.Timestamp]:
    scope = config["scope"]["label_interval"]
    start, end = _utc(scope["start"]), _utc(scope["end_exclusive"])
    if start != pd.Timestamp("2015-01-01T00:00:00Z") or end != pd.Timestamp("2021-01-01T00:00:00Z"):
        raise ValueError("v2 interval is fixed to [2015-01-01, 2021-01-01) UTC")
    return start, end


def _make_bars(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    if timeframe == "H4":
        raw = resample(df, "H4")
    elif timeframe == "M15":
        raw = resample(df, "M15")
    elif timeframe == "M1":
        raw = df.rename(columns={"time": "open_time"}).copy()
        raw["close_time"] = raw.open_time + pd.Timedelta(minutes=1)
        raw["_m1_count"] = 1
        raw["_complete"] = True
        raw["_bad_m1"] = ~raw._valid_price
        raw["_segment"] = raw._segment
        raw["source"] = raw.source.astype(str)
        return raw
    else:
        raise ValueError("v2 timeframe must be M1 or M15")
    raw["open_time"] = pd.to_datetime(raw.open_time, utc=True)
    raw["close_time"] = pd.to_datetime(raw.close_time, utc=True)
    raw["open_time"] = raw.open_time.dt.as_unit("ns")
    raw["close_time"] = raw.close_time.dt.as_unit("ns")
    t = df.time
    # Reuse the canonical resampler boundaries so NY DST and final short trading
    # buckets match the project; validate each bucket against every nominal minute.
    from ..data.resample import bucket_bounds
    opens, closes = bucket_bounds(t, timeframe)
    key = pd.DataFrame({"open_time": opens.to_numpy(), "close_time": closes.to_numpy(),
                        "time": t.to_numpy(), "valid": df._valid_price.to_numpy(),
                        "segment": df._segment.to_numpy(), "source": df.source.to_numpy(),
                        "source_change": df._source_change.to_numpy(), "mixed": df._mixed.to_numpy()})
    grouped = key.groupby(["open_time", "close_time"], sort=True)
    counts = grouped.size()
    expected = ((counts.index.get_level_values("close_time") - counts.index.get_level_values("open_time")) /
                pd.Timedelta(minutes=1)).astype(int)
    info = pd.DataFrame({"_m1_count": counts.to_numpy(), "_expected": expected}, index=counts.index).reset_index()
    # _prepare already rejects duplicate and off-minute timestamps. The exact count
    # inside the canonical bucket therefore proves every nominal minute is present.
    info["_complete"] = info._m1_count.eq(info._expected)
    info["_bad_m1"] = grouped.valid.apply(lambda x: not bool(x.all())).to_numpy()
    info["_segment"] = grouped.segment.last().to_numpy()
    info["_source_change"] = grouped.source_change.any().to_numpy()
    info["_mixed"] = grouped.mixed.any().to_numpy() | (grouped.source.nunique().to_numpy() > 1)
    info["_has_gap"] = ~info._complete
    out = raw.merge(info, on=["open_time", "close_time"], how="left", validate="one_to_one")
    out["_complete"] = out._complete.fillna(False)
    out["_bad_m1"] = out._bad_m1.fillna(True)
    out["_source_change"] = out._source_change.fillna(False)
    out["_mixed"] = out._mixed.fillna(True) | out.source.eq("mixed")
    out["_has_gap"] = out._has_gap.fillna(True)
    return out


def _features(values: np.ndarray, lookback: int, history: int, minimum: int, quantile: float):
    close = pd.Series(values, dtype="float64")
    logp = np.log(close)
    ret = logp.diff()
    path = ret.abs().rolling(lookback, min_periods=lookback).sum()
    er = logp.diff(lookback).abs().div(path.where(path.ne(0)))
    er = er.mask(path.eq(0), 0.0)
    vol = ret.rolling(lookback, min_periods=lookback).std(ddof=0)
    q_er = er.rolling(history, min_periods=minimum).quantile(quantile, interpolation="linear").shift(1)
    q_vol = vol.rolling(history, min_periods=minimum).quantile(quantile, interpolation="linear").shift(1)
    return [x.to_numpy(dtype=float, na_value=np.nan) for x in (er, q_er, vol, q_vol)]


def _label_arrays(frame: pd.DataFrame, config: dict, segment_col: str = "segment_id") -> pd.DataFrame:
    f = config["features"]
    th = config["thresholds"]
    n = len(frame)
    er = np.full(n, np.nan); erq = np.full(n, np.nan); vol = np.full(n, np.nan); volq = np.full(n, np.nan)
    valid = frame["_valid_observation"].to_numpy(bool)
    segments = frame[segment_col].to_numpy()
    for seg in pd.unique(segments[valid]):
        ix = np.flatnonzero(valid & (segments == seg))
        if not len(ix):
            continue
        vals = frame.loc[ix, "mid_close"].to_numpy(float)
        a, b, c, d = _features(vals, int(f["lookback_bars"]), int(th["history_bars"]),
                               int(th["minimum_prior_values"]), float(th["quantile"]))
        er[ix], erq[ix], vol[ix], volq[ix] = a, b, c, d
    ready = valid & np.isfinite(er) & np.isfinite(erq) & np.isfinite(vol) & np.isfinite(volq)
    strong, high = ready & (er > erq), ready & (vol > volq)
    trend_state = np.full(n, None, object); vol_state = np.full(n, None, object); quad = np.full(n, None, object)
    trend_state[ready] = np.where(strong[ready], "strong", "weak")
    vol_state[ready] = np.where(high[ready], "high", "low")
    quad[ready] = np.where(strong[ready], "trend_strong_volatility_", "trend_weak_volatility_") + np.where(high[ready], "high", "low")
    frame["trend_efficiency"], frame["trend_threshold"] = er, erq
    frame["realized_volatility"], frame["volatility_threshold"] = vol, volq
    frame["trend_state"], frame["volatility_state"], frame["quadrant"] = trend_state, vol_state, quad
    return frame


def build_context(m1: pd.DataFrame, config: dict, dataset_source_id: str | None = None) -> pd.DataFrame:
    """Build causal, completed H4 context. Input is restricted to six 2015–2020 years."""
    _scope(config)
    df = _prepare(m1, dataset_source_id)
    start, end = _scope(config)
    df = df.loc[(df.time >= start) & (df.time < end)].copy().reset_index(drop=True)
    if df.empty:
        return pd.DataFrame(columns=["open_time", "close_time", "mid_close", "trend_efficiency", "trend_threshold",
                                     "realized_volatility", "volatility_threshold", "trend_state", "volatility_state",
                                     "quadrant", "session", "source", "segment_id", "source_segment_id", "complete",
                                     "valid_observation", "gap_since_previous_valid_bar", "quality_reason"])
    bars = _make_bars(df, "H4")
    bars["mid_close"] = (pd.to_numeric(bars.bid_close, errors="coerce") + pd.to_numeric(bars.ask_close, errors="coerce")) / 2
    bars["source_segment_id"] = bars._segment.astype("int64")
    # A segment's first completed bucket anchors price but has no within-segment return.
    source_change = bars._source_change.to_numpy(bool)
    valid_price = np.isfinite(bars.mid_close.to_numpy(float)) & (bars.mid_close.to_numpy(float) > 0)
    valid = bars._complete.to_numpy(bool) & ~bars._bad_m1.to_numpy(bool) & ~bars._mixed.to_numpy(bool) & valid_price
    bars["_valid_observation"] = valid
    bars["segment_id"] = bars.source_segment_id
    # A source-change bucket is deliberately null, but belongs to the new segment anchor.
    bars["_valid_observation"] = valid
    bars = _label_arrays(bars, config)
    for col in ("trend_efficiency", "trend_threshold", "realized_volatility", "volatility_threshold",
                "trend_state", "volatility_state", "quadrant"):
        bars.loc[source_change, col] = None
    reason = np.select([bars._mixed.to_numpy(bool), source_change, ~bars._complete.to_numpy(bool), ~valid,
                        ~np.isfinite(bars.trend_threshold.to_numpy(float))],
                       ["mixed_source", "source_change", "incomplete_resampled_bar", "invalid_price", "insufficient_history"],
                       default="ok")
    bars["quality_reason"] = reason
    bars["session"] = _session_array(bars.close_time)
    bars["complete"] = bars._complete.astype(bool)
    bars["valid_observation"] = valid & ~source_change
    bars["gap_since_previous_valid_bar"] = False
    valid_ix = np.flatnonzero(bars.valid_observation.to_numpy(bool))
    for prev, cur in zip(valid_ix[:-1], valid_ix[1:]):
        if (bars.segment_id.iloc[cur] == bars.segment_id.iloc[prev] and
                bars.close_time.iloc[cur] - bars.close_time.iloc[prev] > pd.Timedelta(hours=4)):
            bars.loc[cur, "gap_since_previous_valid_bar"] = True
    bars.loc[bars.gap_since_previous_valid_bar & (bars.quality_reason == "ok"), "quality_reason"] = "gap_since_previous_valid_bar"
    latest_close = df.time.max() + pd.Timedelta(minutes=1)
    bars = bars.loc[(bars.close_time <= latest_close) & (bars.close_time < end) & (bars.close_time >= start)].copy()
    cols = ["open_time", "close_time", "mid_close", "trend_efficiency", "trend_threshold", "realized_volatility",
            "volatility_threshold", "trend_state", "volatility_state", "quadrant", "session", "source",
            "segment_id", "source_segment_id", "complete", "valid_observation",
            "gap_since_previous_valid_bar", "quality_reason"]
    return bars[cols].sort_values("close_time", kind="stable").reset_index(drop=True)


def _target_bars(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    if timeframe == "M1":
        bars = _make_bars(df, "M1")
    elif timeframe == "M15":
        bars = _make_bars(df, "M15")
    else:
        raise ValueError("v2 timeframe must be M1 or M15")
    bars["mid_close"] = (pd.to_numeric(bars.bid_close, errors="coerce") + pd.to_numeric(bars.ask_close, errors="coerce")) / 2
    bars["_valid_observation"] = (bars._complete.to_numpy(bool) & ~bars._bad_m1.to_numpy(bool) &
                                  ~bars._mixed.to_numpy(bool) & np.isfinite(bars.mid_close.to_numpy(float)) &
                                  (bars.mid_close.to_numpy(float) > 0))
    return bars


def build_labels(m1: pd.DataFrame, timeframe: str, config: dict, dataset_source_id: str | None = None,
                 context: pd.DataFrame | None = None) -> pd.DataFrame:
    """Project latest completed H4 context backward to valid M1/M15 target bars."""
    start, end = _scope(config)
    df = _prepare(m1, dataset_source_id)
    df = df.loc[(df.time >= start) & (df.time < end)].copy().reset_index(drop=True)
    if df.empty:
        return pd.DataFrame(columns=LABEL_COLUMNS)
    ctx = build_context(df, config, dataset_source_id) if context is None else context.copy()
    if not ctx.empty:
        ctx["close_time"] = pd.to_datetime(ctx["close_time"], utc=True).dt.as_unit("ns")
    target = _target_bars(df, timeframe)
    target = target.loc[(target.close_time >= start) & (target.close_time < end)].copy().reset_index(drop=True)
    latest_target_close = df.time.max() + pd.Timedelta(minutes=1)
    target = target.loc[target.close_time <= latest_target_close].copy().reset_index(drop=True)
    if target.empty:
        return pd.DataFrame(columns=LABEL_COLUMNS)
    # Keep a target-side reset segment: a bad minute/source switch prevents stale
    # context from becoming visible again until a later H4 context is completed.
    point = df[["time", "_segment", "source", "_source_change", "_valid_price", "_mixed"]].copy()
    point["close_time"] = point.time + pd.Timedelta(minutes=1)
    target = pd.merge_asof(target.sort_values("close_time"), point.sort_values("close_time"), on="close_time",
                           direction="backward", suffixes=("", "_point"), allow_exact_matches=True)
    target["segment_id"] = target._segment.fillna(-1).astype("int64")
    ctx = ctx.sort_values("close_time", kind="stable")
    if ctx.empty:
        projected = target.copy()
        for column in ("trend_efficiency", "trend_threshold", "realized_volatility", "volatility_threshold",
                       "trend_state", "volatility_state", "quadrant", "quality_reason", "source_segment_id"):
            projected[column] = None
        projected["context_close_time"] = pd.Series(pd.NaT, index=projected.index, dtype="datetime64[ns, UTC]")
        projected["context_age"] = pd.Series(pd.NaT, index=projected.index, dtype="timedelta64[ns]")
        projected["context_segment_id"] = np.nan
    else:
        ctx = ctx.rename(columns={"close_time": "context_close_time"})
        projected = pd.merge_asof(target.sort_values("close_time"), ctx.sort_values("context_close_time"),
                                  left_on="close_time", right_on="context_close_time", direction="backward",
                                  suffixes=("", "_ctx"), allow_exact_matches=True)
        projected["context_age"] = projected.close_time - projected.context_close_time
        projected["context_segment_id"] = projected.source_segment_id
    age_ok = projected.context_age.notna() & (projected.context_age < pd.Timedelta(hours=4)) & (projected.context_age >= pd.Timedelta(0))
    same_segment = projected.segment_id.to_numpy() == projected.context_segment_id.fillna(-999).to_numpy()
    target_valid = projected._valid_observation.to_numpy(bool) & projected._valid_price.fillna(False).to_numpy(bool) & ~projected._mixed.fillna(True).to_numpy(bool)
    ok = age_ok.to_numpy(bool) & same_segment & target_valid
    # Project all label fields only when all guards pass; don't skip a latest null context.
    for col in ("trend_efficiency", "trend_threshold", "realized_volatility", "volatility_threshold",
                "trend_state", "volatility_state", "quadrant", "session"):
        if col in projected:
            projected.loc[~ok, col] = None if col.endswith("state") or col in ("quadrant", "session") else np.nan
    context_reason = projected.quality_reason.fillna("no_context").to_numpy()
    reasons = np.select([~projected._complete.to_numpy(bool), ~target_valid, ~age_ok.to_numpy(bool), ~same_segment,
                         context_reason != "ok"],
                        ["incomplete_resampled_bar", "invalid_target", "stale_or_missing_context", "segment_mismatch",
                         context_reason], default="ok")
    projected["quality_reason"] = reasons
    projected["session"] = _session_array(projected.close_time)
    # A gap is diagnostic and does not reset the H4 feature history.
    projected["gap_since_previous_valid_bar"] = False
    if len(projected) > 1:
        valid_ix = np.flatnonzero(target_valid)
        if len(valid_ix) > 1:
            delta = projected.close_time.iloc[valid_ix[1:]].reset_index(drop=True) - projected.close_time.iloc[valid_ix[:-1]].reset_index(drop=True)
            projected.loc[valid_ix[1:], "gap_since_previous_valid_bar"] = delta.to_numpy() > pd.Timedelta(minutes=1 if timeframe == "M1" else 15)
    projected.loc[projected.gap_since_previous_valid_bar & (projected.quality_reason == "ok"), "quality_reason"] = "gap_since_previous_valid_bar"
    # expose stable context key and elapsed age for audit
    return projected[LABEL_COLUMNS].sort_values("close_time", kind="stable").reset_index(drop=True)
