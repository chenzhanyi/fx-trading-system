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

掛單、分批止盈、加倉（目標 risk_basis 的可選鍵，見 target_book.py；沒有這些鍵的目標，動作與以前逐位元組相同）：
- anchor（止損止盈相對成交價）：券商端已成交 ⟹ 止損＝實際成交價 ∓ stop_distance、止盈＝成交價 ± target_distance；
  與現值不同 ⟹ ``reanchor``（送 modify；風險類別 reanchor：風險距離不變，不過組合閘門、凍結時照送）。新開（市價）
  時按當下報價（多單賣價、空單買價）算，成交後再重錨。只有 leg 上記下的距離與目標相同才算重錨；距離變了照一般
  改單判（放寬要過風控）。
- 錨定的掛單在送出前報價已越過掛單價（停損單已觸價、限價單已到價）⟹ 改為市價開倉（同一個 leg），之後重錨。
- tranche（分批止盈的一段）：同一 group 的各段整筆算手數——基準手數按整筆（止損、size_factor）算一次，各段＝
  基準 × 該段比例，按步長向下取整；任一未開的段低於最小手 ⟹ 整筆都不開（記原因，永不併段）。開倉動作帶
  group 與 group_lots（未開各段合計）：組合風控按整筆判、整筆只佔一個倉位名額。
- oco（入場掛單互斥）：任一 oco 掛單已在券商端成交 ⟹ 其他組的 oco 掛單不掛、已掛的撤。
- parent（加倉腿）：主倉（含其各段）已全部在券商端出場 ⟹ 加倉掛單不掛／撤，已成交的加倉腿平倉（引擎隨主倉平倉）。
- fx-next 目標、給了 now：掛單 expire_at 已過 ⟹ 不掛／撤（券商掛單不帶到期，由網關撤）；active_from 未到 ⟹ 先不掛。
"""
from __future__ import annotations

import math

SIDE_OPEN_TYPE = {"long": 0, "short": 1}
PENDING_TYPE = {("long", "limit"): 2, ("short", "limit"): 3, ("long", "stop"): 4, ("short", "stop"): 5}
ALLOWED_WHEN_FROZEN = ("reduce", "tighten", "neutral", "reanchor")
ORDER = {"reduce": 0, "tighten": 1, "neutral": 1, "reanchor": 1, "widen": 2, "new_risk": 3}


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
    if not new or float(new) <= 0:
        return "widen"              # 撤掉止損（改成 0）＝最大的放寬：多空都一樣，不能當收緊在全停／凍結／熔斷時照送
    if old == 0:
        return "tighten"            # 原本沒止損 ⟹ 加上止損是降風險
    better = new > old if side == "long" else new < old
    return "tighten" if better else "widen"


def _epoch(iso):
    import pandas as pd
    return pd.Timestamp(iso).timestamp()


def _tranche(leg):
    return (leg.get("risk_basis") or {}).get("tranche")


def _anchor_px(leg, ref, digits):
    """(sl, tp)：anchor 的距離相對 ref（成交價或當下報價）；沒有距離的那一項用目標的絕對價。"""
    a = leg["risk_basis"]["anchor"]
    d = 1 if leg["side"] == "long" else -1
    sl = round(ref - d * a["stop_distance"], digits) if a.get("stop_distance") else _px(leg["stop"], digits)
    tp = round(ref + d * a["target_distance"], digits) if a.get("target_distance") else _px(leg["target"], digits)
    return sl, tp


def _same_anchor(cur, leg, pt):
    a, b = cur.get("anchor"), leg["risk_basis"].get("anchor")
    if not a or not b:
        return False
    return all((a.get(k) is None) == (b.get(k) is None) and (a.get(k) is None or abs(a[k] - b[k]) < pt / 2)
               for k in ("stop_distance", "target_distance"))


def _crossed(leg, si):
    """錨定的掛單：報價已越過掛單價（券商會拒掛或立刻成交）。"""
    long, px = leg["side"] == "long", leg["price"]
    if leg["type"] == "stop":
        return si["ask"] >= px if long else si["bid"] <= px
    return si["ask"] <= px if long else si["bid"] >= px


def plan(target: dict, legs: dict, retired: set, syminfo: dict, symbol_map: dict, base_lots: float,
         frozen: bool, sizer=None, now: float | None = None) -> tuple[list[dict], list[str]]:
    """返回 (全部候選動作（已排序、已按凍結過濾）, 說明)。調用方每輪只送第一個。

    sizer(leg, 券商品種, 品種限制, "position"|"pending") → (基準手數 | None, 原因, 手數輸入)；None ⟹ 固定 base_lots。
    now：當下時刻（紀元秒）；只用於 fx-next 掛單的 expire_at／active_from。"""

    def new_base(leg, brk, si, kind):
        if sizer is None:
            return base_lots, None, None
        return sizer(leg, brk, si, kind)
    actions, notes = [], []
    want_ids = set()
    fxn = target.get("engine") == "fx_next" and now is not None
    positions, pendings = target.get("positions") or [], target.get("pending") or []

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

    # ── 作廢：oco 已成交、到期、主倉已出場 ──
    def group_of(leg):
        t = _tranche(leg)
        return t["group"] if t else leg["leg_id"]

    def parent_gone(parent):
        if any(lid == parent or lid.startswith(parent + ":") or c.get("group") == parent for lid, c in legs.items()):
            return False
        return any(r == parent or r.startswith(parent + ":") for r in retired)

    filled_oco = {group_of(leg) for leg in pendings if leg["risk_basis"].get("oco")
                  and (legs.get(leg["leg_id"]) or {}).get("kind") == "position"}
    dropped = {}
    for leg in pendings:
        lid, rb = leg["leg_id"], leg["risk_basis"]
        if (legs.get(lid) or {}).get("kind") == "position":
            continue                                       # 已成交：照部位處理（重錨）
        if rb.get("oco") and filled_oco - {group_of(leg)}:
            dropped[lid] = "同一份目標的另一張 oco 掛單已成交，這張作廢"
        elif fxn and leg["expiry"]["expire_at"] is not None and now >= _epoch(leg["expiry"]["expire_at"]):
            dropped[lid] = f"已過引擎的掛單到期時刻 {leg['expiry']['expire_at']}"
        elif rb.get("parent") and parent_gone(rb["parent"]):
            dropped[lid] = f"主倉 {rb['parent']} 已在券商端出場，加倉掛單作廢"
    for leg in positions:
        parent = leg["risk_basis"].get("parent")
        if parent and parent_gone(parent):
            dropped[leg["leg_id"]] = f"主倉 {parent} 已在券商端出場，加倉腿隨主倉平倉"
    for lid, why in dropped.items():
        if lid in legs or lid not in retired:
            notes.append(f"{lid}：{why}")

    # ── 分批的整筆手數 ──
    group_cache = {}

    def group_lots(leg, a_leg, brk, si, kind, pool):
        """(本段手數, 未開各段合計, 未開各段比例, sizing) 或 (None, 原因)。"""
        grp = _tranche(leg)["group"]
        if grp not in group_cache:
            base, why, sizing = new_base(a_leg, brk, si, kind)
            members = [m for m in pool if _tranche(m) and _tranche(m)["group"] == grp
                       and m["leg_id"] not in dropped and m["leg_id"] not in retired and m["leg_id"] not in legs]
            if base is None or why:
                group_cache[grp] = (None, why)
            else:
                lots = {m["leg_id"]: round_lots(base * _tranche(m)["fraction"], si["lot_step"]) for m in members}
                small = [f"{k}={v}" for k, v in lots.items() if v < si["lot_min"] - 1e-9]
                if small:
                    group_cache[grp] = (None, f"分批 {grp} 按整筆基準 {base} 拆段後 {', '.join(small)} 低於最小手 "
                                              f"{si['lot_min']}：整筆不開（不併段）")
                else:
                    group_cache[grp] = (lots, round(sum(lots.values()), 8),
                                        [_tranche(m)["fraction"] for m in members], sizing, base)
        return group_cache[grp]

    def open_action(leg, brk, si, kind, pool, *, action, price, sl, tp, otype):
        lid = leg["leg_id"]
        a_leg = leg if sl == _px(leg["stop"], si["digits"]) else {**leg, "stop": sl}
        if _tranche(leg):
            g = group_lots(leg, a_leg, brk, si, kind, pool)
            if g[0] is None:
                if f"{lid}:{g[1]}" not in seen_notes:
                    seen_notes.add(f"{lid}:{g[1]}")
                    notes.append(f"{lid} 不{'開' if action == 'open' else '掛'}：{g[1]}")
                return None
            lots, total, fracs, sizing, _base = g
            want = lots[lid]
            a = {"action": action, "leg_id": lid, "risk": "new_risk", "sym": brk, "type": otype, "lots": want,
                 "price": price, "sl": sl, "tp": tp, "ticket": 0, "side": leg["side"], "group": _tranche(leg)["group"],
                 "group_lots": total, "group_split": dict(lots)}      # 各段手數：風控放行時記下，後續各段照它開
            if sizer is not None:
                a.update(base=want, sizing={**sizing, "frac": _tranche(leg)["fraction"], "tranche_fracs": fracs})
            else:
                a.update(base=want)
        else:
            base, why, sizing = new_base(a_leg, brk, si, kind)
            if base is None or why:
                notes.append(f"{lid} 不{'開' if action == 'open' else '掛'}：{why}")
                return None
            frac = float(leg["risk_basis"].get("remaining_fraction", 1.0)) if action == "open" else 1.0
            want = round_lots(base * frac, si["lot_step"])
            if want < si["lot_min"] - 1e-9:
                notes.append(f"{lid} 手數 {base}×{frac} 取整後 {want} 低於最小手 {si['lot_min']}，不開"
                             if action == "open" else f"{lid} 掛單手數 {want} 低於最小手，不掛")
                return None
            a = {"action": action, "leg_id": lid, "risk": "new_risk", "sym": brk, "type": otype, "lots": want,
                 "price": price, "sl": sl, "tp": tp, "ticket": 0, "side": leg["side"]}
            if sizer is not None:
                a.update(base=base, sizing={**sizing, "frac": frac})
        anchor = leg["risk_basis"].get("anchor")
        if anchor:
            a["anchor"] = anchor
        return a

    def reanchor(leg, cur, d, pt):
        """券商端已成交的錨定 leg：止損止盈按實際成交價重錨。返回動作或 None。"""
        sl, tp = _anchor_px(leg, cur["price"], d)
        if _same(cur["sl"], sl, pt) and _same(cur["tp"], tp, pt):
            return None
        if _same_anchor(cur, leg, pt):
            return {"action": "reanchor", "op": "modify", "leg_id": leg["leg_id"], "risk": "reanchor",
                    "sym": cur["sym"], "type": -1, "lots": 0.0, "price": 0.0, "sl": sl, "tp": tp,
                    "ticket": cur["ticket"], "reanchor": {"fill": cur["price"], **leg["risk_basis"]["anchor"],
                                                          "from_sl": cur["sl"], "from_tp": cur["tp"]}}
        cls = _sl_class(leg["side"], cur["sl"], sl, pt)
        return {"action": "modify", "leg_id": leg["leg_id"], "risk": cls or "neutral", "sym": cur["sym"],
                "type": -1, "lots": 0.0, "price": 0.0, "sl": sl, "tp": tp, "ticket": cur["ticket"]}

    seen_notes = set()
    for leg in positions:
        lid = leg["leg_id"]
        if lid in dropped:
            continue
        want_ids.add(lid)
        brk, si = info(leg["symbol"])
        if si is None:
            continue
        d, pt = si["digits"], si["point"]
        if lid in retired:
            notes.append(f"{lid} 已在券商端平倉退役，不重開（等策略下一份目標拿掉它）")
            continue
        frac = float(leg["risk_basis"]["remaining_fraction"])
        anchored = bool(leg["risk_basis"].get("anchor"))
        sl, tp = _px(leg["stop"], d), _px(leg["target"], d)
        cur = legs.get(lid)
        if cur is None:
            if anchored:
                sl, tp = _anchor_px(leg, si["ask"] if leg["side"] == "long" else si["bid"], d)
            a = open_action(leg, brk, si, "position", positions, action="open", price=0.0, sl=sl, tp=tp,
                            otype=SIDE_OPEN_TYPE[leg["side"]])
            if a is not None:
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
        if anchored:
            a = reanchor(leg, cur, d, pt)
            if a is not None:
                actions.append(a)
            continue
        cls = _sl_class(leg["side"], cur["sl"], sl, pt)
        tp_changed = not _same(cur["tp"], tp, pt)
        if cls or tp_changed:
            actions.append({"action": "modify", "leg_id": lid, "risk": cls or "neutral", "sym": brk, "type": -1,
                            "lots": 0.0, "price": 0.0, "sl": sl, "tp": tp, "ticket": cur["ticket"]})

    for leg in pendings:
        lid = leg["leg_id"]
        if lid in dropped:
            continue
        want_ids.add(lid)
        brk, si = info(leg["symbol"])
        if si is None:
            continue
        d, pt = si["digits"], si["point"]
        price, sl, tp = _px(leg["price"], d), _px(leg["stop"], d), _px(leg["target"], d)
        cur = legs.get(lid)
        anchored = bool(leg["risk_basis"].get("anchor"))
        if lid in retired:
            notes.append(f"{lid} 已退役，不重掛")
            continue
        if cur is None:
            act = leg["risk_basis"].get("active_from")
            if fxn and act is not None and now < _epoch(act):
                notes.append(f"{lid} 引擎 {act} 才開始讓它成交，先不掛")
                continue
            if anchored and _crossed(leg, si):
                msl, mtp = _anchor_px(leg, si["ask"] if leg["side"] == "long" else si["bid"], d)
                notes.append(f"{lid} 報價已越過掛單價 {price}：改為市價開倉，成交後按成交價重錨")
                a = open_action(leg, brk, si, "position", pendings, action="open", price=0.0, sl=msl, tp=mtp,
                                otype=SIDE_OPEN_TYPE[leg["side"]])
            else:
                a = open_action(leg, brk, si, "pending", pendings, action="pending", price=price, sl=sl, tp=tp,
                                otype=PENDING_TYPE[(leg["side"], leg["type"])])
            if a is not None:
                actions.append(a)
            continue
        if cur["kind"] == "position":
            if anchored:
                a = reanchor(leg, cur, d, pt)
                if a is not None:
                    actions.append(a)
                continue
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
        elif a["risk"] == "reanchor":
            r = a["reanchor"]
            notes.append(f"{a['leg_id']} 券商成交價 {r['fill']}：止損止盈按同一距離重錨（{r['from_sl']}→{a['sl']}，"
                         f"{r['from_tp']}→{a['tp']}）")
    actions.sort(key=lambda a: ORDER[a["risk"]])
    return actions, notes
