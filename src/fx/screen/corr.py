"""相關性門：在通過五道門的策略之間，按品種分組比調參段每日盈虧（點）的皮爾遜相關係數。

每日序列：調參段內每個工作日（UTC 週一至週五）一個值，當天出場的成交按手數加權點數相加，沒有出場記 0。
相關高於 max_correlation 的一對只留一個。留哪個事先定死、只看調參段：
  1. 參數鄰域穩健比例（門 4 的 ratio）高的留下；沒有可挪參數的（ratio 為空）按 0 算；
  2. 並列，調參段成交筆數多的留下；
  3. 再並列，代號字母序靠前的留下。
按這個順序逐個看，與已留下的任何一個相關過高就去掉，標「與 X 高度相關」（X 是相關最高的那個已留下的）。
不看驗證段的成績。
"""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd


def priority_key(code: str, ratio, n_trades: int):
    return (-(ratio if ratio is not None else 0.0), -int(n_trades), code)


def pearson(a: pd.Series, b: pd.Series) -> float | None:
    x, y = a.to_numpy(float), b.to_numpy(float)
    if len(x) < 3 or x.std() == 0 or y.std() == 0:
        return None
    return float(np.corrcoef(x, y)[0, 1])


def dedupe(cands: list[dict], series: dict, threshold: float, *, tolerance: float = 0.0) -> tuple[dict, dict]:
    """cands：[{code, ratio, n_trades}]；series：{代號: 每日序列（同一索引）}。

    返回 ({代號: 結論}, {代號: {代號: 相關係數}})。結論 {"kept": bool, "with": X, "corr": r, "label": 文案}。
    """
    order = sorted(cands, key=lambda c: priority_key(c["code"], c["ratio"], c["n_trades"]))
    mat = {c["code"]: {} for c in cands}
    for i, a in enumerate(cands):
        for b in cands[i + 1:]:
            r = pearson(series[a["code"]], series[b["code"]])
            mat[a["code"]][b["code"]] = r
            mat[b["code"]][a["code"]] = r
    kept, out = [], {}
    for c in order:
        hits = [(mat[c["code"]][k], k) for k in kept
                if mat[c["code"]][k] is not None and mat[c["code"]][k] > threshold + tolerance]
        if hits:
            r, k = max(hits)
            out[c["code"]] = {"kept": False, "with": k, "corr": r, "label": f"與 {k} 高度相關（{r:.2f}），不保留"}
        else:
            kept.append(c["code"])
            out[c["code"]] = {"kept": True, "with": None, "corr": None, "label": "保留"}
    return out, mat


def correlation_summary(targets, out: dict, refused: dict, ctx) -> dict:
    from .core import GATE_NAMES, daily_pips
    a, b = ctx.ranges["tune"]
    days = pd.date_range(a.normalize(), b - pd.Timedelta(days=1), freq="D", tz="UTC")
    days = days[days.day_of_week < 5]
    thr = float(ctx.cfg["max_correlation"])
    rows, groups = {}, {}
    for t in targets:
        rec, base = out[t.code]
        rows[t.code] = {"code": t.code, "name": t.name, "symbol": t.symbol, "timeframe": t.timeframe,
                        "version": t.version, "sheet_sha256": t.sheet_sha256, "code_sha256": t.code_sha256,
                        "passed": rec["passed"], "stopped_at": rec["stopped_at"],
                        "result": "通過五道門" if rec["passed"]
                        else f"淘汰於門 {rec['stopped_at']}「{GATE_NAMES[rec['stopped_at']]}」",
                        "correlation": None}
        if rec["passed"]:
            s = daily_pips(base, ctx.symbols[t.symbol], ctx.cfg["lots"]).reindex(days, fill_value=0.0)
            groups.setdefault(t.symbol, []).append(
                ({"code": t.code, "ratio": rec["gates"]["4"].get("ratio"),
                  "n_trades": rec["gates"]["1"]["n_trades"]}, s))
    corr = {}
    for sym, items in sorted(groups.items()):
        cands = [c for c, _ in items]
        concl, mat = dedupe(cands, {c["code"]: s for c, s in items}, thr)
        corr[sym] = {"codes": sorted(c["code"] for c in cands), "matrix": mat}
        for code, c in concl.items():
            rows[code]["correlation"] = c
            if not c["kept"]:
                rows[code]["result"] = c["label"]
    for code, why in refused.items():
        rows[code] = {"code": code, "refused": why, "result": "沒有篩選：" + why, "passed": False, "correlation": None}
    return {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "threshold": thr, "config": ctx.cfg,
            "rule": "按品種分組，調參段每日盈虧（點）的皮爾遜相關係數高於門檻的一對只留一個："
                    "鄰域穩健比例高的留下，並列看調參段筆數多的，再並列按代號字母序",
            "strategies": dict(sorted(rows.items())), "groups": corr,
            "survivors": sorted(c for c, r in rows.items() if r.get("passed") and (r.get("correlation") or {}).get("kept", False))}
