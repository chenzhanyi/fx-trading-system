"""Stable, persisted inputs used to decide whether two backtests can be compared."""
from __future__ import annotations

import math

import pandas as pd

FIELDS = (
    "start", "end", "segment", "holdout", "data_fingerprint", "symbol", "timeframe",
    "warmup_from", "day_boundary", "cost_model", "spread_source", "spread_pips",
    "spread_floor_enabled", "spread_floor_pips", "slippage_pips",
    "commission_usd_per_lot", "trade_through_pips", "sizing", "lots", "risk_pct",
    "initial_balance", "deps_sha256", "pnl_units",
)
LABELS = {
    "start": "回測起點", "end": "回測終點", "segment": "資料段", "holdout": "保留段",
    "data_fingerprint": "行情指紋", "symbol": "品種", "timeframe": "週期",
    "warmup_from": "預熱起點", "day_boundary": "日界線", "cost_model": "成本模式",
    "spread_source": "點差來源", "spread_pips": "固定點差（點）", "spread_floor_enabled": "點差下限",
    "spread_floor_pips": "點差下限值（點）", "slippage_pips": "滑點（點）",
    "commission_usd_per_lot": "每手佣金（美元）", "trade_through_pips": "穿價要求（點）",
    "sizing": "倉位模式", "lots": "固定手數", "risk_pct": "風險比例",
    "initial_balance": "初始資金", "deps_sha256": "引擎／成交規則指紋", "pnl_units": "損益單位",
}


def derive_comparison_basis(params: dict, summary: dict | None = None) -> dict:
    """Derive only values supported by the saved run artifact; absent != zero/default."""
    p, s = (params if isinstance(params, dict) else {}), (summary if isinstance(summary, dict) else {})
    v = {k: p.get(k) for k in FIELDS}
    if "spread_source" not in p and "cost_model" in p:
        v["spread_source"] = p["cost_model"]
    if p.get("cost_model") == "data":
        v["spread_pips"] = None
    if "spread_floor_enabled" not in p:
        if "spread_floor_pips" in p:
            v["spread_floor_enabled"] = p["spread_floor_pips"] is not None
        elif p.get("cost_model") == "fixed":
            v["spread_floor_enabled"] = False
    if p.get("sizing") == "fixed":
        v["risk_pct"] = None
    elif p.get("sizing") == "risk":
        v["lots"] = None
    if v.get("spread_floor_enabled") is False:
        # A configured number while disabled is contradictory evidence, not an effective floor.
        contradictory_floor = p.get("spread_floor_pips") is not None
        v["spread_floor_pips"] = None
    else:
        contradictory_floor = False
    if "pnl_units" not in p and "net_pnl_usd" in s and "expectancy_pips" in s:
        v["pnl_units"] = ["USD", "pips"]

    # Normalize equivalent ISO instants; malformed values remain missing.
    for key in ("start", "end", "warmup_from"):
        if v[key] is not None:
            try:
                if not isinstance(v[key], str):
                    raise ValueError
                t = pd.Timestamp(v[key])
                if pd.isna(t):
                    raise ValueError
                if t.tzinfo is None:
                    t = t.tz_localize("UTC")
                v[key] = t.tz_convert("UTC").isoformat().replace("+00:00", "Z")
            except (TypeError, ValueError, OverflowError):
                v[key] = None

    allowed = {"cost_model": {"data", "fixed"}, "spread_source": {"data", "fixed"},
               "sizing": {"fixed", "risk"}}
    invalid = set()
    for key, choices in allowed.items():
        if not isinstance(v[key], str) or v[key] not in choices:
            invalid.add(key)
    if isinstance(v["spread_source"], str) and isinstance(v["cost_model"], str) and v["spread_source"] != v["cost_model"]:
        invalid.add("spread_source")
    if type(v["holdout"]) is not bool:
        invalid.add("holdout")
    if type(v["spread_floor_enabled"]) is not bool:
        invalid.add("spread_floor_enabled")
    if contradictory_floor:
        invalid.add("spread_floor_pips")
    if v["cost_model"] == "fixed" and v["spread_floor_enabled"] is True:
        invalid.update(("spread_floor_enabled", "spread_floor_pips"))
    numeric = ("spread_pips", "spread_floor_pips", "slippage_pips", "commission_usd_per_lot",
               "trade_through_pips", "lots", "risk_pct", "initial_balance")
    for key in numeric:
        val = v[key]
        if val is not None:
            valid = not isinstance(val, bool) and isinstance(val, (int, float))
            if valid:
                try:
                    valid = math.isfinite(val) and val >= 0
                except OverflowError:
                    valid = False
            if not valid:
                invalid.add(key)
    if p.get("sizing") == "fixed" and v["lots"] is None:
        invalid.add("lots")
    if p.get("sizing") == "risk" and v["risk_pct"] is None:
        invalid.add("risk_pct")
    fp = v["data_fingerprint"]
    if not isinstance(fp, dict) or not all(isinstance(fp.get(x), str) and fp.get(x).strip() for x in ("scheme", "sha256")) or type(fp.get("rows")) is not int or fp["rows"] < 0:
        invalid.add("data_fingerprint")
    if not isinstance(v["deps_sha256"], str) or not v["deps_sha256"].strip():
        invalid.add("deps_sha256")
    for key in ("symbol", "timeframe", "day_boundary"):
        if not isinstance(v[key], str) or not v[key].strip():
            invalid.add(key)
    if v["segment"] is not None and (not isinstance(v["segment"], str) or not v["segment"].strip()):
        invalid.add("segment")
    if not isinstance(v["pnl_units"], list) or not v["pnl_units"] or any(x not in ("USD", "pips") for x in v["pnl_units"]):
        invalid.add("pnl_units")
    for key in invalid:
        v[key] = None
    missing = [k for k in FIELDS if k in invalid or v[k] is None and not (
        (k == "segment" and "segment" in p) or
        (k == "spread_pips" and p.get("cost_model") == "data") or
        (k == "spread_floor_pips" and v.get("spread_floor_enabled") is False) or
        (k == "lots" and p.get("sizing") == "risk") or (k == "risk_pct" and p.get("sizing") == "fixed")
    )]
    provenance = {"entrypoint": p.get("entrypoint"), "strategy_key": p.get("strategy_key"),
                  "strategy": p.get("strategy"), "strategy_freeze": p.get("strategy_freeze")}
    return {"schema": "comparison_basis_v1", "fields": v, "provenance": provenance,
            "missing": missing, "legacy": bool(missing)}


def compare_bases(bases: list[dict]) -> dict:
    fields = [b["fields"] for b in bases]
    mismatched, missing = [], []
    for name in FIELDS:
        vals = [f.get(name) for f in fields]
        indices = [i for i, b in enumerate(bases) if name in b["missing"]]
        item = {"field": name, "label": LABELS[name], "values": vals, "missing_run_indices": indices}
        if indices:
            missing.append(item)
        # Missingness itself is not evidence of a mismatch.
        known = [vals[i] for i in range(len(vals)) if i not in indices]
        if len(known) > 1 and any(x != known[0] for x in known[1:]):
            mismatched.append(item)
    status = "reference_only" if missing else ("mismatch" if mismatched else "aligned")
    comparable = status == "aligned"
    return {"mismatched_fields": mismatched, "missing_fields": missing,
            "comparable": comparable, "status": status,
            "ui": {"rank": comparable, "deltas": comparable, "overlay_default": comparable}}


