"""Price-only, preregistered v2 quality metrics; no strategy or trade inputs."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _utc_col(frame: pd.DataFrame, col: str) -> pd.Series:
    return pd.to_datetime(frame[col], utc=True)


def evaluate_quality(context: pd.DataFrame, labels_m15: pd.DataFrame, config: dict, symbol: str) -> dict:
    """Return deterministic JSON-serializable future-separation, run and occupancy gates."""
    spec = config["quality_acceptance"]
    if spec.get("read_strategy_results", True):
        raise ValueError("quality acceptance must not read strategy results")
    ctx = context.copy().reset_index(drop=True)
    if not ctx.empty:
        ctx["close_time"] = _utc_col(ctx, "close_time")
    labels = labels_m15.copy().reset_index(drop=True)
    if not labels.empty:
        labels["close_time"] = _utc_col(labels, "close_time")
    start, end = pd.Timestamp(spec["start"]), pd.Timestamp(spec["end_exclusive"])
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    end = end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")
    ctx = ctx.loc[(ctx.close_time >= start) & (ctx.close_time < end)].sort_values("close_time").reset_index(drop=True)
    labels = labels.loc[(labels.close_time >= start) & (labels.close_time < end)].sort_values("close_time").reset_index(drop=True)

    # Forward ER is evaluation-only. Future closes stay within the same source/reset
    # segment and the preregistered six-year interval; the right edge is censored.
    h = int(spec["future_metric"]["horizon_valid_H4_bars"])
    closes = pd.to_numeric(ctx.mid_close, errors="coerce").to_numpy(float) if len(ctx) else np.array([])
    quadrants = ctx.quadrant.astype("object").to_numpy() if len(ctx) else np.array([], object)
    segments = ctx.segment_id.to_numpy() if len(ctx) else np.array([], dtype=int)
    times = ctx.close_time.to_numpy() if len(ctx) else np.array([], dtype="datetime64[ns]")
    complete = ctx.complete.to_numpy(bool) if len(ctx) and "complete" in ctx else np.ones(len(ctx), dtype=bool)
    observed = ctx.valid_observation.to_numpy(bool) if len(ctx) and "valid_observation" in ctx else complete
    valid_context = complete & observed & np.isfinite(closes) & (closes > 0)
    effective = np.flatnonzero(valid_context)
    vals = {"strong": [], "weak": []}
    for pos, i in enumerate(effective):
        if quadrants[i] is None or pd.isna(quadrants[i]):
            continue
        future_ix = effective[pos + 1:pos + h + 1]
        if len(future_ix) != h or not np.all(segments[future_ix] == segments[i]):
            continue
        path_values = np.r_[closes[i], closes[future_ix]]
        path = np.abs(np.diff(np.log(path_values))).sum()
        value = abs(np.log(path_values[-1] / path_values[0])) / path if path else 0.0
        state = "strong" if str(quadrants[i]).startswith("trend_strong_") else "weak"
        vals[state].append(float(value))
    strong, weak = np.asarray(vals["strong"]), np.asarray(vals["weak"])
    minimum = int(spec["future_metric"]["minimum_samples_per_state"])
    mean_strong = float(strong.mean()) if len(strong) else None
    mean_weak = float(weak.mean()) if len(weak) else None
    difference = mean_strong - mean_weak if mean_strong is not None and mean_weak is not None else None
    ratio = (mean_strong / mean_weak if mean_strong is not None and mean_weak not in (None, 0.0) else None)
    future_pass = (len(strong) >= minimum and len(weak) >= minimum and ratio is not None and
                   ratio >= float(spec["future_metric"]["minimum_mean_ratio"]) and
                   difference >= float(spec["future_metric"]["minimum_mean_difference"]))

    # Same-quadrant H4 runs break on null, segment change, or >4h time gap.
    runs: list[int] = []
    current, length, prev_seg, prev_time = None, 0, None, None
    for _, row in ctx.iterrows():
        q = row.get("quadrant")
        seg = row.get("segment_id")
        t = row["close_time"]
        contiguous = prev_time is not None and t - prev_time <= pd.Timedelta(hours=4) and seg == prev_seg
        if pd.isna(q):
            if length:
                runs.append(length)
            current, length = None, 0
        elif not contiguous or q != current:
            if length:
                runs.append(length)
            current, length = q, 1
        else:
            length += 1
        prev_seg, prev_time = seg, t
    if length:
        runs.append(length)
    median_run = float(np.median(runs)) if runs else None
    min_run = float(spec["segment_length"]["minimum_median_bars"])
    run_pass = median_run is not None and median_run >= min_run

    valid_q = labels.loc[labels.quadrant.notna(), "quadrant"] if "quadrant" in labels else pd.Series(dtype=object)
    total = int(len(valid_q))
    qnames = list(config["quadrants"]["labels"])
    occ = {q: (int((valid_q == q).sum()) / total if total else None) for q in qnames}
    lower = float(spec["quadrant_occupancy"]["minimum_fraction_each"])
    upper = float(spec["quadrant_occupancy"]["maximum_fraction_each"])
    occupancy_pass = total > 0 and all(v is not None and lower <= v <= upper for v in occ.values())

    # M15 projected runs are descriptive only: the H4 state repeats across many
    # target rows, so this cannot be used as an independent persistence gate.
    m15_runs: list[int] = []
    m15_current, m15_length, m15_seg, m15_time = None, 0, None, None
    for _, row in labels.iterrows():
        q, seg, t = row.get("quadrant"), row.get("context_segment_id"), row["close_time"]
        contiguous = m15_time is not None and t - m15_time <= pd.Timedelta(minutes=15) and seg == m15_seg
        if pd.isna(q):
            if m15_length:
                m15_runs.append(m15_length)
            m15_current, m15_length = None, 0
        elif not contiguous or q != m15_current:
            if m15_length:
                m15_runs.append(m15_length)
            m15_current, m15_length = q, 1
        else:
            m15_length += 1
        m15_seg, m15_time = seg, t
    if m15_length:
        m15_runs.append(m15_length)
    gates = {"future_trend_separation": bool(future_pass), "h4_median_quadrant_run": bool(run_pass),
             "m15_quadrant_occupancy": bool(occupancy_pass)}
    gate_reasons = {
        "future_trend_separation": ("passed" if future_pass else
            f"requires strong_n and weak_n >= {minimum}, mean_ratio >= {spec['future_metric']['minimum_mean_ratio']}, "
            f"mean_difference >= {spec['future_metric']['minimum_mean_difference']}; observed n={len(strong)}/{len(weak)}, "
            f"ratio={ratio}, difference={difference}"),
        "h4_median_quadrant_run": ("passed" if run_pass else
            f"requires median H4 quadrant run >= {min_run}; observed {median_run}"),
        "m15_quadrant_occupancy": ("passed" if occupancy_pass else
            f"requires every non-null quadrant fraction in [{lower}, {upper}]; observed {occ}"),
    }
    return {
        "schema_version": 1, "ruleset_id": config.get("ruleset_id"), "symbol": str(symbol),
        "interval": {"start": start.isoformat(), "end_exclusive": end.isoformat()},
        "future_metrics": {"horizon_valid_h4_bars": h, "strong_count": int(len(strong)), "weak_count": int(len(weak)),
                           "strong_mean": mean_strong, "weak_mean": mean_weak,
                           "mean_ratio": ratio, "mean_difference": difference, "passed": bool(future_pass)},
        "segment_length": {"timeframe": "H4", "quadrant_run_count": int(len(runs)),
                           "median_bars": median_run, "all_run_lengths_bars": [int(x) for x in runs],
                           "passed": bool(run_pass),
                           "m15_projection_descriptive": {"run_count": int(len(m15_runs)),
                               "median_bars": float(np.median(m15_runs)) if m15_runs else None,
                               "all_run_lengths_bars": [int(x) for x in m15_runs]}},
        "quadrant_occupancy": {"timeframe": "M15", "nonnull_count": total,
                               "null_count": int(labels.quadrant.isna().sum()) if "quadrant" in labels else len(labels),
                               "fractions": occ, "passed": bool(occupancy_pass)},
        "gates": gates, "gate_reasons": gate_reasons, "passed": bool(all(gates.values())),
    }
