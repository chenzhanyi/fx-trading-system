"""目標持倉單 vs 該策略名下實際票據 ⟹ 最少動作（設計草案第五節的差異表）。純函數，不碰 I/O。

實際部位 ``legs``：leg_id → {ticket, kind: position|pending, sym（券商品種）, side, otype, lots, price, sl, tp}。

| 差異 | 動作 | 風險類別 |
|---|---|---|
| 目標有、實際沒有（部位） | open 市價開倉 | new_risk |
| 目標有、實際沒有（掛單） | pending 掛單 | new_risk |
| 實際有、目標沒有 | close 全平／delete 撤單 | reduce（永遠放行） |
| 同一 leg 手數變小 | close 部分平倉 | reduce |
| 止損收緊／止盈變動 | modify | tighten／neutral |
| 止損放寬、掛單改價 | modify | widen／new_risk（P4 由網關的組合風控判定；凍結時擋） |

手數政策：每條 leg 的手數 = 該 leg 的基準手數 × 目標的 remaining_fraction，按券商手數步長向下取整。
- P3（不給 sizer）：基準手數 = 策略的 base_lots；
- P4（給 sizer）：新 leg 的基準手數由 sizer 按真實淨值算（risk_gate.size_base），開倉後存在 leg 上（``base``），
  之後的部分平倉照它算，不隨淨值變動重算；舊 leg 沒有存基準 ⟹ 退回 base_lots。
目標裡的 lots 一律不用。部分平倉後剩餘或平掉的量低於最小手 ⟹ 跳過並記原因。
已平倉退役的 leg（券商端止損止盈觸發或我方全平）不重開：目標還列著它只記一條說明，等策略下一份目標。
每一輪只回傳**一個**動作（票據會因部分平倉換號，下一步必須等新快照再算）。
"""
from __future__ import annotations

import math

SIDE_OPEN_TYPE = {"long": 0, "short": 1}
PENDING_TYPE = {("long", "limit"): 2, ("short", "limit"): 3, ("long", "stop"): 4, ("short", "stop"): 5}
ALLOWED_WHEN_FROZEN = ("reduce", "tighten", "neutral")
ORDER = {"reduce": 0, "tighten": 1, "neutral": 1, "widen": 2, "new_risk": 3}


def round_lots(x: float, step: float) -> float:
    n = math.floor(x / step + 1e-9)
    return round(n * step, 8)


def _px(x, digits):
    return 0.0 if x is None else round(float(x), digits)


def _same(a, b, point):
    return abs(float(a) - float(b)) < point / 2


def _sl_class(side, old, new, point):
    if _same(old, new, point):
        return None
    if old == 0:
        return "tighten"            # 原本沒止損 ⟹ 加上止損是降風險
    better = new > old if side == "long" else new < old
    return "tighten" if better else "widen"


def plan(target: dict, legs: dict, retired: set, syminfo: dict, symbol_map: dict, base_lots: float,
         frozen: bool, sizer=None) -> tuple[list[dict], list[str]]:
    """返回 (全部候選動作（已排序、已按凍結過濾）, 說明)。調用方每輪只送第一個。

    sizer(leg, 券商品種, 品種限制, "position"|"pending") → (基準手數 | None, 原因, 手數輸入)；None ⟹ 固定 base_lots。"""

    def new_base(leg, brk, si, kind):
        if sizer is None:
            return base_lots, None, None
        return sizer(leg, brk, si, kind)
    actions, notes = [], []
    want_ids = set()

    def info(sym):
        brk = symbol_map.get(sym)
        if brk is None:
            notes.append(f"品種 {sym} 不在 symbol_map，略過")
            return None, None
        si = syminfo.get(brk)
        if si is None:
            notes.append(f"EA 快照沒有 {brk} 的交易限制，略過")
            return brk, None
        return brk, si

    for leg in target.get("positions") or []:
        lid = leg["leg_id"]
        want_ids.add(lid)
        brk, si = info(leg["symbol"])
        if si is None:
            continue
        d, pt = si["digits"], si["point"]
        if lid in retired:
            notes.append(f"{lid} 已在券商端平倉退役，不重開（等策略下一份目標拿掉它）")
            continue
        frac = float(leg["risk_basis"]["remaining_fraction"])
        sl, tp = _px(leg["stop"], d), _px(leg["target"], d)
        cur = legs.get(lid)
        if cur is None:
            base, why, sizing = new_base(leg, brk, si, "position")
            if base is None or why:
                notes.append(f"{lid} 不開：{why}")
                continue
            want = round_lots(base * frac, si["lot_step"])
            if want < si["lot_min"] - 1e-9:
                notes.append(f"{lid} 手數 {base}×{frac} 取整後 {want} 低於最小手 {si['lot_min']}，不開")
                continue
            a = {"action": "open", "leg_id": lid, "risk": "new_risk", "sym": brk,
                 "type": SIDE_OPEN_TYPE[leg["side"]], "lots": want, "price": 0.0, "sl": sl, "tp": tp,
                 "ticket": 0, "side": leg["side"]}
            if sizer is not None:
                a.update(base=base, sizing={**sizing, "frac": frac})
            actions.append(a)
            continue
        # 舊 leg 沒存基準手數：固定手數策略退回 base_lots；按風險算手數的策略（base_lots=None）不按比例調整手數
        base = cur.get("base") or base_lots
        if base:
            want = round_lots(base * frac, si["lot_step"])
        else:
            want = cur["lots"]
            notes.append(f"{lid} 沒有記下基準手數，不按比例調整手數")
        if cur["kind"] == "pending":
            notes.append(f"{lid} 目標是部位，券商端仍是掛單（未觸發）；不追價，等它觸發或目標改變")
            continue
        if cur["side"] != leg["side"]:
            notes.append(f"{lid} 方向與券商端不符（目標 {leg['side']}，實際 {cur['side']}），不動")
            continue
        if cur["lots"] - want > si["lot_step"] / 2:
            part = round_lots(cur["lots"] - want, si["lot_step"])
            if want < si["lot_min"] - 1e-9 or part < si["lot_min"] - 1e-9:
                notes.append(f"{lid} 部分平倉跳過：剩 {want}／平 {part} 低於最小手 {si['lot_min']}")
            else:
                actions.append({"action": "close", "leg_id": lid, "risk": "reduce", "sym": brk, "type": -1,
                                "lots": part, "price": 0.0, "sl": 0.0, "tp": 0.0, "ticket": cur["ticket"],
                                "partial": True})
                continue
        elif want - cur["lots"] > si["lot_step"] / 2:
            notes.append(f"{lid} 目標手數大於實際；同一 leg 不加倉（加倉應是新 leg）")
        cls = _sl_class(leg["side"], cur["sl"], sl, pt)
        tp_changed = not _same(cur["tp"], tp, pt)
        if cls or tp_changed:
            actions.append({"action": "modify", "leg_id": lid, "risk": cls or "neutral", "sym": brk, "type": -1,
                            "lots": 0.0, "price": 0.0, "sl": sl, "tp": tp, "ticket": cur["ticket"]})

    for leg in target.get("pending") or []:
        lid = leg["leg_id"]
        want_ids.add(lid)
        brk, si = info(leg["symbol"])
        if si is None:
            continue
        d, pt = si["digits"], si["point"]
        price, sl, tp = _px(leg["price"], d), _px(leg["stop"], d), _px(leg["target"], d)
        cur = legs.get(lid)
        if lid in retired:
            notes.append(f"{lid} 已退役，不重掛")
            continue
        if cur is None:
            base, why, sizing = new_base(leg, brk, si, "pending")
            if base is None or why:
                notes.append(f"{lid} 不掛：{why}")
                continue
            want = round_lots(base, si["lot_step"])
            if want < si["lot_min"] - 1e-9:
                notes.append(f"{lid} 掛單手數 {want} 低於最小手，不掛")
                continue
            a = {"action": "pending", "leg_id": lid, "risk": "new_risk", "sym": brk,
                 "type": PENDING_TYPE[(leg["side"], leg["type"])], "lots": want, "price": price,
                 "sl": sl, "tp": tp, "ticket": 0, "side": leg["side"]}
            if sizer is not None:
                a.update(base=base, sizing={**sizing, "frac": 1.0})
            actions.append(a)
            continue
        if cur["kind"] == "position":
            notes.append(f"{lid} 掛單已在券商端成交；等目標改成部位")
            continue
        moved = not _same(cur["price"], price, pt)
        cls = _sl_class(leg["side"], cur["sl"], sl, pt)
        tp_changed = not _same(cur["tp"], tp, pt)
        if moved or cls or tp_changed:
            actions.append({"action": "modify", "leg_id": lid, "risk": "new_risk" if moved else (cls or "neutral"),
                            "sym": brk, "type": -1, "lots": 0.0, "price": price, "sl": sl, "tp": tp,
                            "ticket": cur["ticket"]})

    for lid, cur in sorted(legs.items()):
        if lid in want_ids:
            continue
        if cur["kind"] == "position":
            actions.append({"action": "close", "leg_id": lid, "risk": "reduce", "sym": cur["sym"], "type": -1,
                            "lots": cur["lots"], "price": 0.0, "sl": 0.0, "tp": 0.0, "ticket": cur["ticket"],
                            "partial": False})
        else:
            actions.append({"action": "delete", "leg_id": lid, "risk": "reduce", "sym": cur["sym"], "type": -1,
                            "lots": 0.0, "price": 0.0, "sl": 0.0, "tp": 0.0, "ticket": cur["ticket"]})

    if frozen:
        kept = []
        for a in actions:
            if a["risk"] in ALLOWED_WHEN_FROZEN:
                kept.append(a)
            else:
                notes.append(f"{a['leg_id']} {a['action']}（{a['risk']}）因策略凍結而不送")
        actions = kept
    for a in actions:
        if a["risk"] == "widen":
            notes.append(f"{a['leg_id']} 放寬止損＝新增風險（由組合風控判定）")
    actions.sort(key=lambda a: ORDER[a["risk"]])
    return actions, notes
