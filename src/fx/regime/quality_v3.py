"""Price-only acceptance metrics for frozen v3 labels."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .labels_v3 import _ols_abs_t


def _auc(strong: np.ndarray, weak: np.ndarray) -> float | None:
    if not len(strong) or not len(weak):
        return None
    # Exact raw-float ties; stable sorting avoids quadratic pair materialization.
    sorted_weak = np.sort(weak)
    left = np.searchsorted(sorted_weak, strong, side="left")
    right = np.searchsorted(sorted_weak, strong, side="right")
    wins = left.sum()
    ties = (right - left).sum()
    return float((wins + 0.5 * ties) / (len(strong) * len(weak)))


def evaluate_quality(context: pd.DataFrame, labels_m15: pd.DataFrame, config: dict, symbol: str) -> dict:
    """Evaluate forward OLS separation, native H4 run length, and M15 occupancy."""
    spec = config["quality_acceptance"]
    if spec.get("read_strategy_results", True):
        raise ValueError("quality acceptance must not read strategy results")
    ctx = context.copy().reset_index(drop=True)
    if not ctx.empty:
        ctx["close_time"] = pd.to_datetime(ctx.close_time, utc=True)
        start = pd.Timestamp(spec["start"]); end = pd.Timestamp(spec["end_exclusive"])
        ctx = ctx.loc[(ctx.close_time >= start) & (ctx.close_time < end)].sort_values("close_time").reset_index(drop=True)
    closes = pd.to_numeric(ctx.mid_close, errors="coerce").to_numpy(float) if len(ctx) else np.array([])
    times = pd.to_datetime(ctx.close_time, utc=True).to_numpy() if len(ctx) else np.array([], dtype="datetime64[ns]")
    segment = ctx.segment_id.to_numpy() if len(ctx) else np.array([], int)
    valid = ((ctx.valid_observation.to_numpy(bool) & ctx.complete.to_numpy(bool) & np.isfinite(closes) & (closes > 0))
             if len(ctx) else np.array([], bool))
    valid_ix = np.flatnonzero(valid)
    horizon = int(spec["future_metric"]["horizon_valid_H4_bars"])
    grouped = {"strong": [], "weak": []}
    counts = {"insufficient_horizon": 0, "segment_boundary": 0, "degenerate": 0, "nonfinite": 0}
    q = ctx.quadrant.astype(object).to_numpy() if len(ctx) else np.array([], object)
    for pos, i in enumerate(valid_ix):
        if pd.isna(q[i]) or not str(q[i]).startswith("trend_"):
            continue
        future = valid_ix[pos + 1:pos + horizon + 1]
        if len(future) != horizon:
            counts["insufficient_horizon"] += 1
            continue
        if np.any(segment[future] != segment[i]) or pd.Timestamp(times[future[-1]]) >= pd.Timestamp("2021-01-01T00:00:00Z"):
            counts["segment_boundary"] += 1
            continue
        value = _ols_abs_t(closes[future])
        if not np.isfinite(value):
            counts["degenerate"] += 1
            continue
        state = "strong" if str(q[i]).startswith("trend_strong_") else "weak"
        grouped[state].append(float(value))
    strong, weak = np.asarray(grouped["strong"]), np.asarray(grouped["weak"])
    min_n = int(spec["future_metric"]["minimum_samples_per_state"])
    sm = float(strong.mean()) if len(strong) else None
    wm = float(weak.mean()) if len(weak) else None
    ratio = sm / wm if sm is not None and wm not in (None, 0.0) else None
    auc = _auc(strong, weak)
    future_pass = (len(strong) >= min_n and len(weak) >= min_n and ratio is not None and auc is not None and
                   ratio >= float(spec["future_metric"]["minimum_mean_ratio"]) and
                   auc >= float(spec["future_metric"]["minimum_mann_whitney_auc"]))
    runs, current, length, prev_seg, prev_time = [], None, 0, None, None
    for row in ctx.itertuples():
        qv, sg, tm = row.quadrant, row.segment_id, row.close_time
        contiguous = prev_time is not None and tm - prev_time <= pd.Timedelta(hours=4) and sg == prev_seg
        if pd.isna(qv) or not contiguous or qv != current:
            if length: runs.append(length)
            length = 0 if pd.isna(qv) else 1
            current = None if pd.isna(qv) else qv
        else:
            length += 1
        prev_seg, prev_time = sg, tm
    if length: runs.append(length)
    med = float(np.median(runs)) if runs else None
    min_run = float(spec["segment_length"]["minimum_median_bars"])
    run_pass = med is not None and med >= min_run
    labels = labels_m15.copy()
    if not labels.empty:
        labels["close_time"] = pd.to_datetime(labels.close_time, utc=True)
        lo, hi = pd.Timestamp(spec["start"]), pd.Timestamp(spec["end_exclusive"])
        labels = labels.loc[(labels.close_time >= lo) & (labels.close_time < hi)]
    names = list(config["quadrants"]["labels"])
    nonnull = labels.quadrant.dropna() if len(labels) and "quadrant" in labels else pd.Series(dtype=object)
    denominator = len(nonnull)
    occupancy = {name: (int((nonnull == name).sum()) / denominator if denominator else None) for name in names}
    low, high = (float(spec["quadrant_occupancy"][x]) for x in ("minimum_fraction_each", "maximum_fraction_each"))
    occ_pass = denominator > 0 and all(x is not None and low <= x <= high for x in occupancy.values())
    gates = {"future_trend_separation": bool(future_pass), "h4_median_quadrant_run": bool(run_pass),
             "m15_quadrant_occupancy": bool(occ_pass)}
    gate_reasons = {
        "future_trend_separation": ("passed" if future_pass else f"requires n>={min_n} per state, ratio>={spec['future_metric']['minimum_mean_ratio']}, AUC>={spec['future_metric']['minimum_mann_whitney_auc']}; observed n={len(strong)}/{len(weak)}, ratio={ratio}, AUC={auc}"),
        "h4_median_quadrant_run": ("passed" if run_pass else f"requires median H4 run >= {min_run}; observed {med}"),
        "m15_quadrant_occupancy": ("passed" if occ_pass else f"requires every nonnull quadrant fraction in [{low}, {high}]; observed {occupancy}"),
    }
    return {"schema_version": 1, "ruleset_id": config.get("ruleset_id"), "symbol": symbol,
            "future_metrics": {"horizon_valid_h4_bars": horizon, "strong_count": len(strong), "weak_count": len(weak),
                "strong_mean": sm, "weak_mean": wm, "mean_ratio": ratio, "mann_whitney_auc": auc,
                "excluded": counts, "passed": bool(future_pass)},
            "segment_length": {"timeframe": "H4", "quadrant_run_count": len(runs), "median_bars": med,
                "all_run_lengths_bars": runs, "passed": bool(run_pass)},
            "quadrant_occupancy": {"timeframe": "M15", "nonnull_count": denominator,
                "null_count": int(labels.quadrant.isna().sum()) if len(labels) else 0,
                "fractions": occupancy, "passed": bool(occ_pass)},
            "gates": gates, "gate_reasons": gate_reasons, "passed": bool(all(gates.values()))}
