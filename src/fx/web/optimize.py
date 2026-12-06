"""Deterministic, bounded candidate planning for web strategy optimization."""
from __future__ import annotations

import itertools
import math
import random

from .api import ApiError

MAX_CASES = 32
MANUAL_DEEP_MAX_CASES = 256


def _number(value, param):
    name = param["name"]
    if "choices" in param:
        if not any(type(value) is type(choice) and value == choice for choice in param["choices"]):
            raise ApiError(400, f"策略參數 {name} 不在允許選項")
        return value
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise ApiError(400, f"策略參數 {name} 應為有限數字")
    if value < param["lo"] or value > param["hi"]:
        raise ApiError(400, f"策略參數 {name} 超出範圍")
    if param.get("is_int") and isinstance(value, float) and not value.is_integer():
        raise ApiError(400, f"策略參數 {name} 應為整數")
    return int(value) if param.get("is_int") else float(value)


def make_cases(params, timeframes, base_tf, body, max_cases=None):
    """Build unique candidate cases, always including the frozen default baseline.

    `params` contains target parameter metadata (name/default/lo/hi/fixed/is_int
    and optional choices); `timeframes` is the explicit allowed timeframe list.
    Manual mode accepts `values: {name: [numbers...]}` and optional `timeframes`.
    Auto mode deterministically samples the declared search space within cap.
    """
    if not isinstance(body, dict):
        raise ApiError(400, "請求格式不對")
    mode = body.get("mode", "manual")
    if mode not in ("manual", "manual_deep", "auto"):
        raise ApiError(400, "mode 只能是 manual、manual_deep 或 auto")
    if mode == "manual_deep" and body.get("basis", "usd") != "usd":
        raise ApiError(400, "手動深度只適用於探索回測")
    limit = MANUAL_DEEP_MAX_CASES if mode == "manual_deep" else MAX_CASES
    if max_cases is not None:
        if type(max_cases) is not int or max_cases < 1:
            raise ValueError("max_cases must be positive")
        limit = min(limit, max_cases)
    allowed_tfs = list(dict.fromkeys(timeframes or [base_tf]))
    if base_tf not in allowed_tfs:
        allowed_tfs.insert(0, base_tf)
    requested_tfs = body.get("timeframes", allowed_tfs if mode == "auto" else [base_tf])
    if not isinstance(requested_tfs, list) or not requested_tfs:
        raise ApiError(400, "timeframes 應為非空清單")
    if any(tf not in allowed_tfs for tf in requested_tfs):
        raise ApiError(400, "判定週期不在策略允許範圍")
    requested_tfs = list(dict.fromkeys(requested_tfs))
    defaults = {p["name"]: _number(p["default"], p) for p in params}
    by_name = {p["name"]: p for p in params}

    if mode != "auto":
        values = body.get("values", {})
        if not isinstance(values, dict):
            raise ApiError(400, "values 應為參數清單")
        axes = {}
        for name, vals in values.items():
            p = by_name.get(name)
            if p is None:
                raise ApiError(400, f"未知策略參數 {name}")
            if p.get("fixed"):
                raise ApiError(400, f"策略參數 {name} 為固定值")
            if not isinstance(vals, list) or not vals:
                raise ApiError(400, f"策略參數 {name} 應提供非空數值清單")
            clean = list(dict.fromkeys(_number(v, p) for v in vals))
            if len(clean) > limit:
                raise ApiError(400, f"候選組合加基準最多 {limit} 組")
            axes[name] = clean
        names = list(axes)
        count = math.prod(len(axes[n]) for n in names) * len(requested_tfs)
        baseline_in_grid = base_tf in requested_tfs and all(defaults[name] in axes[name] for name in names)
        if count + int(not baseline_in_grid) > limit:
            raise ApiError(400, f"候選組合加基準最多 {limit} 組")
        combos = [dict(zip(names, v)) for v in itertools.product(*(axes[n] for n in names))] if names else [{}]
    else:
        axes = {}
        for p in params:
            if p.get("fixed"):
                continue
            name = p["name"]
            if p.get("choices") is not None:
                vals = list(p["choices"])
            else:
                midpoint = p["lo"] + (p["hi"] - p["lo"]) / 2
                if p.get("is_int"):
                    midpoint = round(midpoint)
                vals = list(dict.fromkeys([p["lo"], p["default"], midpoint, p["hi"]]))
            axes[name] = [_number(v, p) for v in vals]
        names = list(axes)
        return _auto_cases(defaults, axes, requested_tfs, base_tf, limit)

    baseline = dict(defaults)
    result, seen = [], set()
    # Baseline is always first, using the strategy's declared base timeframe.
    result.append({"params": baseline, "tf": base_tf, "baseline": True})
    seen.add((base_tf, tuple(sorted(baseline.items()))))
    for combo in combos:
        for tf in requested_tfs:
            merged = {**defaults, **combo}
            key = (tf, tuple(sorted(merged.items())))
            if key in seen:
                continue
            result.append({"params": merged, "tf": tf, "baseline": False})
            seen.add(key)
    return result


def _auto_cases(defaults, axes, timeframes, base_tf, limit):
    baseline = {"params": defaults, "tf": base_tf, "baseline": True}
    cases = [baseline]
    seen = {(base_tf, tuple(defaults.values()))}

    def add(tf, values):
        key = (tf, tuple(values.values()))
        if len(cases) < limit and key not in seen:
            seen.add(key)
            cases.append({"params": values, "tf": tf, "baseline": False})

    names = list(axes)
    grid_size = math.prod(len(values) for values in axes.values()) * len(timeframes)
    if grid_size + int(base_tf not in timeframes) <= limit:
        for combination in itertools.product(*axes.values()):
            for tf in timeframes:
                add(tf, {**defaults, **dict(zip(names, combination))})
        return cases

    for tf in timeframes:
        add(tf, defaults)
    # Give each parameter a trial against the baseline before sampling interactions.
    for name, values in axes.items():
        add(base_tf if base_tf in timeframes else timeframes[0],
            {**defaults, name: next(v for v in values if v != defaults[name])})

    rng = random.Random(0)
    while len(cases) < limit:
        add(rng.choice(timeframes), {**defaults, **{name: rng.choice(values) for name, values in axes.items()}})
    return cases
