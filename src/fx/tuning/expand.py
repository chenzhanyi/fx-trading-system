"""非核心參數單獨掃描與「可擴充參數」標記（2026-11-23 篩選改進計劃第二節第 5 步、第七節裁定）。

只用調參段成績。每個非核心參數單獨掃（其他參數固定在凍結預設值），任一掃描點的每筆期望（點）
比基準（全部預設值）高 20% 以上就標記該參數「可擴充參數」。

判準的明確化（基準可能為零或負數）：
- 掃描點要算數，須有成績且筆數 ≥ ``min_trades``（與 B 類調參段最少筆數同為 20）。
- 基準 > 0：掃描點期望 > 0 且 ≥ 基準 + ratio × |基準|（即 ≥ 1.2 × 基準，含等號）。
- 基準 ≤ 0、缺失或筆數不足：掃描點期望 > 0 即算（此時「基準 + 20%×|基準|」≤ 0，與上式一致）。
- 與預設值相同的掃描點就是基準本身，不參與比較。
"""
from __future__ import annotations

import math


def _num(x) -> bool:
    return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(float(x))


def qualifies(point: dict, baseline: dict | None, *, ratio: float = 0.2, min_trades: int = 20) -> bool:
    e, n = point.get("expectancy_pips"), point.get("n_trades")
    if not (_num(e) and _num(n) and n >= min_trades and e > 0):
        return False
    b = None if baseline is None else baseline.get("expectancy_pips")
    bn = None if baseline is None else baseline.get("n_trades")
    if not (_num(b) and _num(bn) and bn >= min_trades) or b <= 0:
        return True
    return e >= b + ratio * abs(b) - 1e-12


def expand_mark(baseline: dict | None, scans: dict, *, defaults: dict | None = None,
                ratio: float = 0.2, min_trades: int = 20) -> dict:
    """``baseline``：{"expectancy_pips", "n_trades"}（全部預設值）。
    ``scans``：{參數: [{"value", "expectancy_pips", "n_trades"}, ...]}。
    返回 {"expandable": bool, "params": [被標記的參數], "detail": {參數: {...}}, "rules": {...}}。
    """
    if not 0 <= ratio:
        raise ValueError("ratio 不能為負")
    defaults = defaults or {}
    detail, marked = {}, []
    for name in sorted(scans):
        rows = scans[name]
        hits = []
        for row in rows:
            if name in defaults and _num(row.get("value")) and _num(defaults[name]) \
                    and float(row["value"]) == float(defaults[name]):
                continue
            if qualifies(row, baseline, ratio=ratio, min_trades=min_trades):
                hits.append(row.get("value"))
        detail[name] = {"n_points": len(rows), "qualifying_values": hits}
        if hits:
            marked.append(name)
    return {"expandable": bool(marked), "params": marked, "detail": detail,
            "baseline": None if baseline is None else {k: baseline.get(k) for k in ("expectancy_pips", "n_trades")},
            "rules": {"ratio": ratio, "min_trades": min_trades}}
