"""Deterministic per-trade IID and circular moving-block bootstrap for screen v2."""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
import numpy as np
import pandas as pd


def _utc(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _canonical(value):
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda item: str(item[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (pd.Timestamp,)):
        return _utc(value).isoformat()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        return float(format(value, ".17g"))
    return value


def stable_trade_ids(trades: list[dict]) -> list[str]:
    """Derive stable IDs from full canonical trade content plus duplicate occurrence.

    Identical trades are indistinguishable; their occurrence numbers are assigned after
    canonical sorting, so the resulting ID set does not depend on input/DataFrame order.
    Near-identical rows remain ordered by their complete canonical payload.
    """
    payloads = [json.dumps(_canonical(t), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                for t in trades]
    counts: Counter[str] = Counter()
    ids = []
    for payload in payloads:
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        occurrence = counts[digest]
        counts[digest] += 1
        ids.append(f"{digest}:{occurrence:08d}")
    return ids


def close_order(trades: list[dict]) -> list[int]:
    """Stable index order: exit UTC, entry UTC, then canonical trade content ID."""
    ids = stable_trade_ids(trades)
    return sorted(range(len(trades)), key=lambda i: (_utc(trades[i]["exit_time"]),
                                                     _utc(trades[i]["entry_time"]), ids[i]))


def moving_block_length(trades: list[dict]) -> int:
    """Use mean concurrent open trades at each entry; intervals are [entry, exit)."""
    n = len(trades)
    if not n:
        return 0
    raw_entries = np.asarray([_utc(t["entry_time"]).value for t in trades], dtype=np.int64)
    raw_exits = np.asarray([_utc(t["exit_time"]).value for t in trades], dtype=np.int64)
    if np.any(raw_entries == np.iinfo(np.int64).min) or np.any(raw_exits == np.iinfo(np.int64).min):
        raise ValueError("trade timestamps must not be NaT")
    if np.any(raw_exits < raw_entries):
        raise ValueError("trade exit_time must be greater than or equal to entry_time")
    entries = np.sort(raw_entries)
    exits = np.sort(raw_exits)
    overlap_at_entry = []
    for t in entries:
        entered = int(np.searchsorted(entries, t, side="right"))
        already_exited = int(np.searchsorted(exits, t, side="right"))
        overlap_at_entry.append(entered - already_exited)
    mean_open = sum(overlap_at_entry) / n
    return min(n, max(5, math.ceil(mean_open)))


def _sample_means(values: np.ndarray, *, method: str, replicates: int, seed: int,
                  block_length: int = 0) -> np.ndarray:
    n = len(values)
    rng = np.random.Generator(np.random.PCG64(seed))
    result = np.empty(replicates, dtype=float)
    # Bound temporary memory for large histories while keeping one deterministic RNG stream.
    chunk = max(1, min(256, 2_000_000 // max(1, n)))
    for lo in range(0, replicates, chunk):
        count = min(chunk, replicates - lo)
        if method == "iid":
            indexes = rng.integers(0, n, size=(count, n))
        elif method == "moving_block":
            draws = []
            remaining = n
            while remaining:
                starts = rng.integers(0, n, size=(count,))
                take = min(block_length, remaining)
                offsets = (starts[:, None] + np.arange(take)[None, :]) % n
                draws.append(offsets)
                remaining -= take
            indexes = np.concatenate(draws, axis=1)
        else:
            raise ValueError(f"unknown bootstrap method: {method}")
        result[lo:lo + count] = values[indexes].mean(axis=1)
    return result


def bootstrap_bound(values, *, confidence: float, replicates: int = 10_000, seed: int = 20261118,
                    method: str = "iid", block_length: int = 0) -> float | None:
    """One-sided percentile lower bound; callers enforce the precommitted minimum n."""
    v = np.asarray(values, dtype=float)
    if v.ndim != 1 or not np.all(np.isfinite(v)):
        raise ValueError("bootstrap values must be a finite one-dimensional array")
    if not len(v):
        return None
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    if replicates < 1:
        raise ValueError("replicates must be positive")
    if method == "moving_block" and not 1 <= block_length <= len(v):
        raise ValueError("moving block length must be between 1 and sample size")
    samples = _sample_means(v, method=method, replicates=replicates, seed=seed,
                            block_length=block_length)
    return float(np.quantile(samples, 1.0 - confidence, method="linear"))


def bootstrap_summary(trades: list[dict], values, *, confidence: float, replicates: int = 10_000,
                      seed: int = 20261118) -> dict:
    """Return IID and moving-block lower bounds with their fixed method metadata."""
    v = np.asarray(values, dtype=float)
    if len(trades) != len(v):
        raise ValueError("trades and expectancy values must have equal length")
    if v.ndim != 1 or not np.all(np.isfinite(v)):
        raise ValueError("bootstrap values must be a finite one-dimensional array")
    for t in trades:
        entry, exit = _utc(t["entry_time"]), _utc(t["exit_time"])
        if pd.isna(entry) or pd.isna(exit) or exit < entry:
            raise ValueError("trade timestamps must be valid and exit_time >= entry_time")
    order = close_order(trades)
    ordered = v[order]
    block_len = moving_block_length(trades)
    iid = bootstrap_bound(ordered, confidence=confidence, replicates=replicates, seed=seed, method="iid")
    block = bootstrap_bound(ordered, confidence=confidence, replicates=replicates, seed=seed,
                            method="moving_block", block_length=block_len) if len(v) else None
    return {"confidence": confidence, "replicates": replicates, "seed": seed,
            "iid_lower_bound": iid, "moving_block_lower_bound": block,
            "lower_bound": min(iid, block) if iid is not None and block is not None else None,
            "block_length": block_len, "n_trades": len(v),
            "order": "close_time_then_entry_time_then_stable_trade_id",
            "block_sampling": "circular_contiguous_close_order_blocks_truncated_at_n",
            "interval": "entry_inclusive_exit_exclusive"}


def stable_expectancy_id(trade: dict) -> str:
    """Public single-row form of the same stable key, useful in reports/tests."""
    return stable_trade_ids([trade])[0]
