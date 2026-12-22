"""通用截斷測試：數據截到 T 跑一次、完整數據跑一次，T 之前的決策必須逐筆相同。

比對內容：
- T 之前已平倉的交易（出場所在 M1 的收盤 ≤ T）逐筆逐欄相同；
- 被拒指令（發生在 T 之前）相同；
- T 之前已結束的掛單（成交、撤銷、被替換、被拒：所在 M1 收盤 ≤ T；過期：過期時刻 ≤ T）逐筆相同；
- T 時刻的狀態（餘額、持倉含中途改動、部分平倉與已走過的 MFE/MAE、待成交指令、生效中的掛單、
  已平倉筆數）相同。策略在 ctx.closed_trades 裡看到的就是 T 之前已平倉的成交，已在第一條裡比對。
"""
from __future__ import annotations

from time import perf_counter

import pandas as pd

from .gate import M1_STEP
from .simulation import run_backtest


def _utc(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _closed_by(trades, T):
    return [t for t in trades if t["exit_reason"] != "end_of_data" and t["exit_time"] + M1_STEP <= T]


def _rejects_by(rejects, T):
    return [r for r in rejects
            if ((r["bar_time"] + M1_STEP <= T) if r["bar_time"] is not None else (r["signal_time"] <= T))]


def _orders_by(orders, T):
    out = []
    for o in orders:
        if o["status"] == "end_of_data":
            continue
        done = o["end_time"] <= T if o["status"] == "expired" else o["end_time"] + M1_STEP <= T
        if done:
            out.append(o)
    return out


def _diff(a, b, path="") -> str | None:
    if isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return f"{path}: 欄位不同 {sorted(a.keys() ^ b.keys())}"
        for k in a:
            d = _diff(a[k], b[k], f"{path}.{k}")
            if d:
                return d
        return None
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return f"{path}: 長度 {len(a)} ≠ {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            d = _diff(x, y, f"{path}[{i}]")
            if d:
                return d
        return None
    if type(a) is not type(b) and not (isinstance(a, float) and isinstance(b, float)):
        return f"{path}: {a!r} ≠ {b!r}"
    return None if a == b else f"{path}: {a!r} ≠ {b!r}"


def check_truncation(strategy_factory, m1: pd.DataFrame, cut_times, *, full_result=None,
                     progress=None, timings=None, **run_kwargs) -> dict:
    """strategy_factory() 每次返回新策略對象。不一致就拋 AssertionError；返回各 T 的比對計數。"""
    def emit(message):
        if progress is not None:
            progress(message)

    timing = timings if timings is not None else {}
    timing.setdefault("cuts", [])
    m1 = m1.copy()
    m1["time"] = pd.to_datetime(m1["time"], utc=True)
    cuts = [_utc(T) for T in cut_times]
    # Callers that already performed the required full rerun can provide it,
    # avoiding a third identical full-history pass. Keep the standalone path
    # unchanged, and require a snapshot for every cut so comparisons stay exact.
    full = full_result
    if full is None:
        full_started = perf_counter()
        emit(f"PROGRESS phase=truncation stage=baseline event=start cuts={len(cuts)}")
        full = run_backtest(m1, strategy_factory(), snapshots=cuts, **run_kwargs)
        timing["baseline_seconds"] = perf_counter() - full_started
        emit(f"PROGRESS phase=truncation stage=baseline event=end elapsed_seconds={timing['baseline_seconds']:.3f}")
    else:
        missing = [T for T in cuts if T not in full.snapshots]
        if missing:
            raise ValueError(f"完整回測缺少 {len(missing)} 個截斷點快照；請以 snapshots 傳入所有切點")
        timing["baseline_seconds"] = 0.0
        timing["baseline_reused"] = True
    report = {}
    for index, T in enumerate(cuts, 1):
        cut_started = perf_counter()
        emit(f"PROGRESS phase=truncation cut_index={index} cut_total={len(cuts)} cut_time={T.isoformat()} event=start")
        part = m1[m1["time"] + M1_STEP <= T].reset_index(drop=True)
        trunc = run_backtest(part, strategy_factory(), end=T, **run_kwargs)
        a, b = _closed_by(trunc.trades, T), _closed_by(full.trades, T)
        d = (_diff(a, b, "trades") or _diff(_rejects_by(trunc.rejects, T), _rejects_by(full.rejects, T), "rejects")
             or _diff(_orders_by(trunc.orders, T), _orders_by(full.orders, T), "orders")
             or _diff(trunc.final_state, full.snapshots[T], "state"))
        if d:
            elapsed = perf_counter() - cut_started
            timing["cuts"].append({"index": index, "total": len(cuts), "cut": T.isoformat(),
                                   "seconds": elapsed, "passed": False})
            timing["cuts_seconds"] = sum(x["seconds"] for x in timing["cuts"])
            emit(f"PROGRESS phase=truncation cut_index={index} cut_total={len(cuts)} cut_time={T.isoformat()} event=end elapsed_seconds={elapsed:.3f} passed=false")
            raise AssertionError(f"截斷於 {T} 與完整數據不一致：{d}")
        snap = full.snapshots[T]
        pos = snap["position"]
        report[T] = {"closed": len(a), "open": pos is not None,
                     "pending": snap["pending"] is not None,
                     "partial": bool(pos and pos.get("partial_exits")),
                     "order": snap.get("order") is not None}
        elapsed = perf_counter() - cut_started
        timing["cuts"].append({"index": index, "total": len(cuts), "cut": T.isoformat(),
                               "seconds": elapsed, "passed": True})
        timing["cuts_seconds"] = sum(x["seconds"] for x in timing["cuts"])
        emit(f"PROGRESS phase=truncation cut_index={index} cut_total={len(cuts)} cut_time={T.isoformat()} event=end elapsed_seconds={elapsed:.3f} passed=true")
    return report
