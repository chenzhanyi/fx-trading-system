"""賬本輸出：runs/<run_id>/ 下的成交明細、被拒指令、掛單記錄、運行參數與摘要。

一筆成交一行。分批平倉的成交，各次部分平倉記在該行的 partial_exits 裡，pnl_usd 是全部分批的合計；
資金曲線與回撤按「每次落袋」（部分平倉、最後平倉）逐次累加，沒有分批時與逐筆累加相同。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


def _jsonable(x):
    if isinstance(x, pd.Timestamp):
        return x.isoformat()
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, (np.floating, np.integer)):
        return x.item()
    return x


def summarize(trades: list[dict], initial_balance: float) -> dict:
    n = len(trades)
    out = {"n_trades": n, "initial_balance": initial_balance}
    if n == 0:
        return out
    pnl = np.array([t["pnl_usd"] for t in trades])
    pips = np.array([t["pnl_pips"] for t in trades])
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    n_partial = sum(len(t.get("partial_exits") or ()) for t in trades)
    if n_partial:                                    # 有分批：資金曲線按每次落袋展開
        steps = []
        for t in trades:
            parts = t.get("partial_exits") or ()
            steps += [x["pnl_usd"] for x in parts]
            steps.append(t["pnl_usd"] - sum(x["pnl_usd"] for x in parts))
        equity = initial_balance + np.cumsum(np.array(steps))
    else:
        equity = initial_balance + np.cumsum(pnl)
    peak = np.maximum.accumulate(np.concatenate([[initial_balance], equity]))[1:]
    dd = peak - equity
    k = int(np.argmax(dd))
    by_reason = {}
    for t in trades:
        r = by_reason.setdefault(t["exit_reason"], {"n": 0, "pnl_usd": 0.0, "pnl_pips": 0.0})
        r["n"] += 1
        r["pnl_usd"] += t["pnl_usd"]
        r["pnl_pips"] += t["pnl_pips"]
    out.update({
        "win_rate": len(wins) / n,
        "avg_win_usd": float(wins.mean()) if len(wins) else 0.0,
        "avg_loss_usd": float(losses.mean()) if len(losses) else 0.0,
        "payoff_ratio": (float(wins.mean() / -losses.mean())
                         if len(wins) and len(losses) and losses.mean() < 0 else None),
        "expectancy_usd": float(pnl.mean()),
        "expectancy_pips": float(pips.mean()),
        "net_pnl_usd": float(pnl.sum()),
        "final_balance": float(equity[-1]),
        "max_drawdown_usd": float(dd[k]),
        "max_drawdown_pct": float(dd[k] / peak[k] * 100) if peak[k] > 0 else None,
        "by_exit_reason": by_reason,
        "cost_usd": {
            "spread": float(sum(t["spread_cost_usd"] for t in trades)),
            "slippage": float(sum(t["slippage_usd"] for t in trades)),
            "total": float(sum(t["cost_usd"] for t in trades)),
        },
        "first_entry": trades[0]["entry_time"], "last_exit": trades[-1]["exit_time"],
    })
    if n_partial:
        out["n_partial_exits"] = n_partial
        out["n_trades_with_partials"] = sum(1 for t in trades if t.get("partial_exits"))
    n_order = sum(1 for t in trades if t.get("entry_order"))
    if n_order:
        out["n_order_entries"] = n_order
    return out


def write_run(run_dir: Path, result, extra_params: dict | None = None) -> dict:
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=False)
    summary = summarize(result.trades, result.params["initial_balance"])
    summary["n_rejects"] = len(result.rejects)
    summary["n_decisions"] = result.n_decisions
    params = {**result.params, **(extra_params or {})}
    files = {"trades.json": result.trades, "rejects.json": result.rejects,
             "params.json": params, "summary.json": summary}
    orders = getattr(result, "orders", None) or []
    if orders:
        summary["n_orders"] = len(orders)
        files["orders.json"] = orders
    for name, obj in files.items():
        (run_dir / name).write_text(json.dumps(_jsonable(obj), ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    return summary
