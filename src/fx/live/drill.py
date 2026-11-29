"""演練目標生產者（P3）：按腳本寫出一串 fx.target_book，逐一走過網關的全部動作。離線測試與日後 Demo02 實測共用。

兩條演練管道（登記表 config/live_routing.yaml 裡的 drill-demo-a / drill-demo-b）。步驟：

| 步 | 管道 | 目標 | 網關應做 |
|---|---|---|---|
| 0 | a | L1 多 | 開倉 |
| 1 | a | L1、L2 多 | 加倉（新 leg） |
| 2 | a | L1 止損收緊、止盈改 | 改單 |
| 3 | a | L1 剩一半 | 部分平倉（a 的基準手數 0.02 ⟹ 平 0.01） |
| 4 | a | 拿掉 L2 | 全平 |
| 5 | a | 掛 P1 買入停損、P2 賣出限價 | 掛單 ×2 |
| 6 | a | 拿掉 P1 | 撤單 |
| 7 | b | S1 空（與 a 的 L1 同品種反向） | 開倉（對沖） |
| 8 | a、b | 全空 | 平倉、撤單 |

價位都相對於參考價（EURUSD 現價）。目標每份 valid_until = as_of + validity。
"""
from __future__ import annotations

import hashlib

import pandas as pd

from .recorder import TargetRecorder
from .target_book import SCHEMA, SCHEMA_VERSION, intent_sha256, iso_utc, validate

PIPELINES = {"drill-demo-a": "drill_demo_a:v1", "drill-demo-b": "drill_demo_b:v1"}
PIP = 0.0001
N_STEPS = 9


def _h(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _pos(leg, side, stop, target, frac=1.0, symbol="EURUSD"):
    return {"leg_id": leg, "symbol": symbol, "side": side, "state": "entering", "lots": None,
            "stop": round(stop, 5), "target": None if target is None else round(target, 5),
            "entry_time": None, "entry_price": None,
            "risk_basis": {"size_factor": 1.0, "entry_lots": None, "remaining_fraction": frac,
                           "entry_stop_distance_pips": None, "stop_distance_pips": None}}


def _pend(leg, side, typ, price, stop, target, symbol="EURUSD"):
    return {"leg_id": leg, "symbol": symbol, "side": side, "type": typ, "price": round(price, 5), "lots": None,
            "stop": round(stop, 5), "target": None if target is None else round(target, 5),
            "expiry": {"expire_at": None, "bars_left": None}, "order_ref": None,
            "risk_basis": {"size_factor": 1.0, "stop_distance_pips": round(abs(price - stop) / PIP, 6)}}


def script(p: float) -> list[dict]:
    """每一步：{管道: (positions, pending)}；只列這一步有變的管道。"""
    L1 = _pos("L1", "long", p - 50 * PIP, p + 100 * PIP)
    L1m = _pos("L1", "long", p - 30 * PIP, p + 80 * PIP)
    L1h = _pos("L1", "long", p - 30 * PIP, p + 80 * PIP, frac=0.5)
    L2 = _pos("L2", "long", p - 50 * PIP, p + 100 * PIP)
    P1 = _pend("P1", "long", "stop", p + 30 * PIP, p - 20 * PIP, p + 90 * PIP)
    P2 = _pend("P2", "short", "limit", p + 40 * PIP, p + 80 * PIP, p - 20 * PIP)
    S1 = _pos("S1", "short", p + 50 * PIP, p - 100 * PIP)
    a, b = "drill-demo-a", "drill-demo-b"
    return [
        {a: ([L1], [])},
        {a: ([L1, L2], [])},
        {a: ([L1m, L2], [])},
        {a: ([L1h, L2], [])},
        {a: ([L1h], [])},
        {a: ([L1h], [P1, P2])},
        {a: ([L1h], [P2])},
        {b: ([S1], [])},
        {a: ([], []), b: ([], [])},
    ]


def build_book(pipeline, seq, as_of, valid_until, positions, pending, recorded_at=None) -> dict:
    sid = PIPELINES[pipeline]
    book = {
        "schema": SCHEMA, "schema_version": SCHEMA_VERSION, "strategy_id": sid, "engine": "native",
        "engine_version": _h("drill-engine"),
        "strategy_fingerprint": {"code_sha256": _h(sid + ":code"), "sheet_sha256": _h(sid + ":sheet")},
        "pipeline": pipeline, "seq": seq, "as_of_bar": iso_utc(as_of), "valid_until": iso_utc(valid_until),
        "decision_timeframe": "M1", "status": "ok", "invalid_reason": None,
        "positions": positions, "pending": pending,
        "risk_basis": {"sizing": {"mode": "fixed", "lots": 0.01, "risk_pct": None}, "initial_balance": None,
                       "pip_size": PIP, "contract_size": 100000.0, "lot_step": 0.01, "min_lot": 0.01},
        "shadow": {"balance": 0.0, "equity": 0.0, "n_closed": 0, "n_decisions": seq, "as_of": None},
        "recorded_at": iso_utc(recorded_at or as_of),
    }
    book["intent_sha256"] = intent_sha256(book)
    validate(book)
    return book


def emit(root, step: int, *, ref_price: float, now, validity=pd.Timedelta(hours=2)) -> list[dict]:
    """把第 step 步寫進目標檔（append_book：seq 緊接、判定根遞增）。返回寫下的目標。"""
    if not 0 <= step < N_STEPS:
        raise ValueError(f"步驟只能是 0–{N_STEPS - 1}")
    rec = TargetRecorder(root)
    now = pd.Timestamp(now)
    out = []
    for pipeline, (pos, pend) in script(ref_price)[step].items():
        last = rec.last(pipeline)
        seq = 1 if last is None else last["seq"] + 1
        as_of = now.floor("min")
        if last is not None and as_of <= pd.Timestamp(last["as_of_bar"]):
            as_of = pd.Timestamp(last["as_of_bar"]) + pd.Timedelta(minutes=1)
        out.append(rec.append_book(build_book(pipeline, seq, as_of, as_of + validity, pos, pend, recorded_at=now)))
    return out


def emit_invalid(root, pipeline: str, *, now, reason="演練：無效目標") -> dict:
    rec = TargetRecorder(root)
    last = rec.last(pipeline)
    now = pd.Timestamp(now).floor("min")
    seq = 1 if last is None else last["seq"] + 1
    as_of = now if last is None or now > pd.Timestamp(last["as_of_bar"]) else pd.Timestamp(last["as_of_bar"]) + pd.Timedelta(minutes=1)
    book = build_book(pipeline, seq, as_of, as_of + pd.Timedelta(hours=1), [], [])
    book.update(status="invalid", invalid_reason=reason, positions=None, pending=None)
    book["intent_sha256"] = intent_sha256(book)
    validate(book)
    return rec.append_book(book)
