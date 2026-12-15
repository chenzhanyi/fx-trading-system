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
| 9 | a | 掛 P3 買入停損（參考價 + 3 點），止損止盈相對成交價（anchor：止損 20 點、止盈 40 點） | 掛單；成交後按實際成交價重錨 |
| 10 | a | P3（照舊）＋ L3 兩段分批：L3:x0 半倉、止盈成交價 + 3 點；L3:r 半倉、不設止盈；止損都相對成交價 20 點 | 分兩張票開倉（各 0.01）；L3:x0 在自己的券商止盈出場 |
| 11 | a | 全空 | 平倉、撤單 |

價位都相對於參考價（EURUSD 現價）。目標每份 valid_until = as_of + validity。

第 9～11 步（掛單成交重錨、分批止盈）在 Demo02 的驗收：
- 第 9 步：P3 觸發後（行情要先漲到參考價 + 3 點；等不到可用 --price 把參考價設得更貼近賣價），券商端 P3 的
  止損＝實際成交價 − 20 點、止盈＝成交價 + 40 點。成交價與掛單價不同 ⟹ 帳本有 action=reanchor 的指令（op modify，
  帶 reanchor{fill, stop_distance, target_distance, from_sl, from_tp}）；相同 ⟹ 只有 fill 事件（帶 order_price、anchor）。
- 第 10 步：L3:x0、L3:r 各一張 0.01 手（drill-demo-a 基準 0.02 × 0.5），止損都是各自成交價 − 20 點；L3:x0 止盈
  ＝成交價 + 3 點、L3:r 沒有止盈。L3:x0 觸及止盈由券商平倉（歷史註釋帶 [tp]），網關對賬記 leg_gone（退役，不重開），
  L3:r 不受影響；兩張的 trade_closed 帶同一個 group（drill_demo_a:v1/L3）。
- 第 11 步：P3、L3:r 平倉，未觸發的掛單撤單。
"""
from __future__ import annotations

import hashlib

import pandas as pd

from .recorder import TargetRecorder
from .target_book import SCHEMA, SCHEMA_VERSION, intent_sha256, iso_utc, validate

PIPELINES = {"drill-demo-a": "drill_demo_a:v1", "drill-demo-b": "drill_demo_b:v1"}
PIP = 0.0001
N_STEPS = 9                 # P3 的基本演練（第 0～8 步）
N_ALL = 12                  # 加上第 9～11 步（掛單成交重錨、分批止盈）


def _h(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _pos(leg, side, stop, target, frac=1.0, symbol="EURUSD", **extra):
    out = {"leg_id": leg, "symbol": symbol, "side": side, "state": "entering", "lots": None,
           "stop": round(stop, 5), "target": None if target is None else round(target, 5),
           "entry_time": None, "entry_price": None,
           "risk_basis": {"size_factor": 1.0, "entry_lots": None, "remaining_fraction": frac,
                          "entry_stop_distance_pips": None, "stop_distance_pips": None}}
    out["risk_basis"].update(extra)
    return out


def _pend(leg, side, typ, price, stop, target, symbol="EURUSD", **extra):
    out = {"leg_id": leg, "symbol": symbol, "side": side, "type": typ, "price": round(price, 5), "lots": None,
           "stop": round(stop, 5), "target": None if target is None else round(target, 5),
           "expiry": {"expire_at": None, "bars_left": None}, "order_ref": None,
           "risk_basis": {"size_factor": 1.0, "stop_distance_pips": round(abs(price - stop) / PIP, 6)}}
    out["risk_basis"].update(extra)
    return out


def _anchor(stop_pips, target_pips):
    return {"stop_distance": round(stop_pips * PIP, 10),
            "target_distance": None if target_pips is None else round(target_pips * PIP, 10)}


def script(p: float) -> list[dict]:
    """每一步：{管道: (positions, pending)}；只列這一步有變的管道。"""
    L1 = _pos("L1", "long", p - 50 * PIP, p + 100 * PIP)
    L1m = _pos("L1", "long", p - 30 * PIP, p + 80 * PIP)
    L1h = _pos("L1", "long", p - 30 * PIP, p + 80 * PIP, frac=0.5)
    L2 = _pos("L2", "long", p - 50 * PIP, p + 100 * PIP)
    P1 = _pend("P1", "long", "stop", p + 30 * PIP, p - 20 * PIP, p + 90 * PIP)
    P2 = _pend("P2", "short", "limit", p + 40 * PIP, p + 80 * PIP, p - 20 * PIP)
    S1 = _pos("S1", "short", p + 50 * PIP, p - 100 * PIP)
    # 第 9～11 步：掛單成交重錨、分批止盈（止損止盈都相對成交價；L3 的兩段按整筆基準 0.02 各拆 0.5）
    p3 = p + 3 * PIP
    P3 = _pend("P3", "long", "stop", p3, p3 - 20 * PIP, p3 + 40 * PIP, anchor=_anchor(20, 40))
    P3f = _pos("P3", "long", p3 - 20 * PIP, p3 + 40 * PIP, anchor=_anchor(20, 40))
    L3a = _pos("L3:x0", "long", p - 20 * PIP, p + 3 * PIP, anchor=_anchor(20, 3),
               tranche={"group": "L3", "fraction": 0.5, "index": 0})
    L3r = _pos("L3:r", "long", p - 20 * PIP, None, anchor=_anchor(20, None),
               tranche={"group": "L3", "fraction": 0.5, "index": None})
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
        {a: ([], [P3])},
        {a: ([P3f, L3a, L3r], [])},
        {a: ([], [])},
    ]


def build_book(pipeline, seq, as_of, valid_until, positions, pending, recorded_at=None, *, strategy_id=None,
               fingerprint=None) -> dict:
    """strategy_id／fingerprint 省略 ⟹ 用本模組兩條演練管道的登記（E4 工作站的演練條目由包管理器傳入包內的值）。"""
    sid = strategy_id or PIPELINES[pipeline]
    fp = fingerprint or {"code_sha256": _h(sid + ":code"), "sheet_sha256": _h(sid + ":sheet")}
    book = {
        "schema": SCHEMA, "schema_version": SCHEMA_VERSION, "strategy_id": sid, "engine": "native",
        "engine_version": _h("drill-engine"),
        "strategy_fingerprint": dict(fp),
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
    if not 0 <= step < N_ALL:
        raise ValueError(f"步驟只能是 0–{N_ALL - 1}")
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
