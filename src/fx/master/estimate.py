"""所有來源都沒有整根時，替取用的 bid-only 根估一次 ask（發布時凍結，永不重算）。

依序：own（同來源前幾個交易日同時段實時點差中位數，即 spread.py 原規則）
     → pooled（其他來源同規則中位數 × 倍率；倍率只放大不縮小）
     → fixed（篩選「統一較差點差」）。
只用「該分鐘之前的交易日、且 recv_time ≤ 決策時刻 τ」的實時樣本。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..bridge.spread import reconstruct_backfill_asks
from .core import ASK, BID, NS, _ns

OBS_COLS = ["time", "backfill", "spread_avg", "point", "digits", *BID]


def _observations(frame: pd.DataFrame, tau: int) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame(columns=OBS_COLS)
    live = ~frame["backfill"].fillna(False).astype(bool).to_numpy()
    known = _ns(frame["recv_time"]) <= tau
    return frame.loc[live & known, OBS_COLS].copy()


def _median_spread(obs: pd.DataFrame, targets: pd.DataFrame, session: dict, params: dict):
    frame = pd.concat([obs.assign(backfill=False), targets.assign(backfill=True, spread_avg=np.nan)],
                      ignore_index=True, sort=False)
    frame["time"] = pd.to_datetime(frame["time"], utc=True)
    out = reconstruct_backfill_asks(
        frame, session, max_lookback_days=params["lookback_days"], max_sessions=params["max_sessions"],
        window_minutes=params["window_minutes"], min_samples=params["min_samples"],
        min_sessions=params["min_sessions"])
    tail = out.iloc[len(obs):].reset_index(drop=True)
    return [(float(row.ask_spread_pts), int(row.ask_reference_n), int(row.ask_reference_sessions))
            if row.ask_rule == "fill_previous_sessions_median" else None
            for row in tail.itertuples(index=False)]


def _factor(own: pd.DataFrame, other: pd.DataFrame, t_min: int, params: dict) -> tuple[float, int]:
    lo = pd.Timestamp(t_min - params["lookback_days"] * 86400 * NS, unit="ns", tz="UTC")
    a = own.loc[pd.to_datetime(own["time"], utc=True) >= lo, ["time", "spread_avg"]]
    b = other.loc[pd.to_datetime(other["time"], utc=True) >= lo, ["time", "spread_avg"]]
    both = a.merge(b.groupby("time", as_index=False)["spread_avg"].median(), on="time", suffixes=("_own", "_other"))
    both = both[np.isfinite(both[["spread_avg_own", "spread_avg_other"]].to_numpy(dtype=float)).all(axis=1)]
    if len(both) < params["factor_min_common_minutes"]:
        return 1.0, len(both)
    own_med, other_med = float(both["spread_avg_own"].median()), float(both["spread_avg_other"].median())
    if other_med <= 0:
        return 1.0, len(both)
    return max(1.0, own_med / other_med), len(both)


def estimate_asks(targets: list[dict], obs_frames: dict, symbol: str, session: dict, policy: dict,
                  pip_size: float) -> list[dict]:
    """targets: [{t, tau, source, row(dict 原始行)}]；回傳與 targets 同序的 ask 欄位補丁。"""
    params = policy["ask_estimate"]
    out: list[dict | None] = [None] * len(targets)
    groups: dict[tuple, list[int]] = {}
    for k, target in enumerate(targets):
        groups.setdefault((target["source"], target["tau"]), []).append(k)
    for (source, tau), ks in groups.items():
        rows = pd.DataFrame([targets[k]["row"] for k in ks])
        rows = rows.assign(time=pd.to_datetime(rows["time"], utc=True))
        target_frame = rows.loc[:, [c for c in OBS_COLS if c in rows.columns]]
        own_obs = _observations(obs_frames.get(source), tau)
        own = _median_spread(own_obs, target_frame, session, params) if len(own_obs) else [None] * len(ks)
        others = [_observations(obs_frames.get(s), tau) for s in policy["priority"] if s != source]
        others = [frame for frame in others if len(frame)]
        pooled = [None] * len(ks)
        factor, n_common = 1.0, 0
        if others and any(value is None for value in own):
            other_obs = pd.concat(others, ignore_index=True)
            pooled = _median_spread(other_obs, target_frame, session, params)
            factor, n_common = _factor(own_obs, other_obs, int(rows["time"].min().value), params)
        for pos, k in enumerate(ks):
            row = targets[k]["row"]
            point, digits = float(row["point"]), int(row["digits"])
            if own[pos] is not None:
                spread, n, sessions = own[pos]
                rule, extra = "master_est_own", {}
            elif pooled[pos] is not None:
                base, n, sessions = pooled[pos]
                spread = base * factor
                rule, extra = "master_est_pooled", {"pooled_spread_pts": base, "factor": factor,
                                                    "factor_common_minutes": n_common}
            else:
                spread = float(params["fixed_spread_pips"][symbol]) * pip_size / point
                n, sessions = 0, 0
                rule, extra = "master_est_fixed", {}
            asks = {col: round(float(row[bid]) + spread * point, digits) for bid, col in zip(BID, ASK)}
            out[k] = {**asks, "ask_rule": rule, "ask_spread_pts": float(spread), "ask_reference_n": int(n),
                      "ask_reference_sessions": int(sessions), "ask_provenance": "master_estimated",
                      "estimate": {"rule": rule, "spread_pts": float(spread), **extra}}
    return out
