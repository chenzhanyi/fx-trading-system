"""紙上帳（實盤並軌 P5：同事策略紙上對照期；設計草案第九節第 2 步「只記不送」）。

登記表裡 ``mode: paper`` 的策略照常走完整條鏈——目標持倉單 → 補差（diff.plan）→ P4 組合風控（手數按 EA 回報的
真實淨值算）——但動作**永不**交給下單 EA（不論總開關），而是按當下 EA 回報的買／賣價成交在這本虛擬帳上：

- 市價開倉：多單成交在賣價（ask）、空單在買價（bid）；平倉（全平、部分平）：多單在買價、空單在賣價；
- 掛單：記下價位，之後每份 EA 快照檢查觸發（買入限價 ask ≤ 價、買入停損 ask ≥ 價、賣出限價 bid ≥ 價、
  賣出停損 bid ≤ 價），觸發即按當下報價成交；
- 止損、止盈：每份 EA 快照檢查（多單看買價、空單看賣價），觸及即按當下報價平倉（快照之間的跳空照實反映）；
- 部分平倉照 MT4：平掉的一段記為已平倉（註釋 ``to #新票``），餘下換新的虛擬票號——P4 的連虧合併照原樣可用。
- 分批止盈的各段（diff 的 tranche）各是一條紙上 leg、各自的止盈，逐份快照各自觸發；已平倉記錄帶 group，
  紙上風控的連虧把同組各段併成一筆。重錨（reanchor）照改單處理：止損止盈按紙上成交價、同一距離重設。

每一筆成交、觸發先寫網關帳本（``paper_fill``，含當時報價與 EA 時鐘），重啟時重放即恢復同一本帳；紙上的風控決定記
``paper_decision``（與真倉的 ``risk_decision`` 同一份輸入格式，``replay-decisions`` 一併重算）；紙上的風控狀態
（日起點、峰值、熔斷、已平倉交易）記 ``paper_risk``，由一本**獨立**的 RiskBook 承接：紙上策略不佔、也不受真帳戶
的額度與全停，但它自己的熔斷、每策略統計照算。

純狀態（無 I/O、無時鐘）；成交價、觸發都由網關在收到 EA 快照時算好、寫進事件，這裡只重放。
"""
from __future__ import annotations

from .risk_gate import RiskBook

PAPER_TICKET_BASE = 900_000_000          # 虛擬票號從這裡起算（與真票號分開，一眼可辨）
MAX_FILLS_SHOWN = 50
SIDE_TYPE = {"long": 0, "short": 1}
PAPER_EVENTS = ("paper_fill", "paper_risk", "paper_decision")   # 網關帳本裡紙上帳的事件種類


def triggered(leg: dict, bid: float, ask: float) -> tuple[str, float] | None:
    """這條紙上 leg 在此報價下是否觸發：返回 (op, 成交價) 或 None。op：trigger（掛單成交）／sl／tp。"""
    k, ty = leg["kind"], leg["otype"]
    if k == "pending":
        if (ty == 2 and ask <= leg["price"]) or (ty == 4 and ask >= leg["price"]):
            return "trigger", ask
        if (ty == 3 and bid >= leg["price"]) or (ty == 5 and bid <= leg["price"]):
            return "trigger", bid
        return None
    long = leg["side"] == "long"
    px = bid if long else ask
    sl, tp = leg.get("sl") or 0.0, leg.get("tp") or 0.0
    if sl and (px <= sl if long else px >= sl):
        return "sl", px
    if tp and (px >= tp if long else px <= tp):
        return "tp", px
    return None


class PaperBook:
    """紙上策略的虛擬持倉、已平倉段與獨立風控狀態；只由網關帳本事件改變。"""

    def __init__(self, risk_cfg):
        self.legs: dict[str, dict] = {}            # sid → leg_id → {ticket, kind, sym, side, otype, lots, price, sl, tp, base}
        self.retired: dict[str, set] = {}
        self.closed: list[dict] = []               # 券商式已平倉記錄（供紙上 RiskBook 計已實現盈虧與連虧）
        self.done: set = set()                     # (sid, seq, leg_id, action)：這一版目標已成交過的動作，不重做
        self.fills: list[dict] = []                # 最近的成交（顯示用）
        self.next_ticket = PAPER_TICKET_BASE + 1
        self.risk = RiskBook(risk_cfg)

    def new_ticket(self) -> int:
        return self.next_ticket

    def apply(self, sid: str, d: dict, at: float):
        op = d["op"]
        legs = self.legs.setdefault(sid, {})
        lid = d["leg_id"]
        for t in (d.get("ticket") or 0, d.get("rest_ticket") or 0):
            if t >= self.next_ticket:
                self.next_ticket = t + 1
        if d.get("seq") is not None and d.get("action"):
            self.done.add((sid, d["seq"], lid, d["action"]))
        if op in ("open", "pending"):
            legs[lid] = {"ticket": d["ticket"], "kind": "position" if op == "open" else "pending", "sym": d["sym"],
                         "side": d["side"], "otype": d["type"], "lots": d["lots"], "price": d["price"],
                         "sl": d["sl"], "tp": d["tp"], "base": d.get("base"), "opened_at": d.get("server_time")}
            for key in ("group", "anchor"):
                if d.get(key) is not None:
                    legs[lid][key] = d[key]
            self.retired.setdefault(sid, set()).discard(lid)
        elif op == "trigger" and lid in legs:
            legs[lid].update(kind="position", otype=SIDE_TYPE[legs[lid]["side"]], price=d["price"])
        elif op in ("modify", "reanchor") and lid in legs:
            legs[lid].update(sl=d["sl"], tp=d["tp"])
            if legs[lid]["kind"] == "pending":
                legs[lid]["price"] = d["order_price"]
        elif op in ("close", "sl", "tp") and lid in legs:
            leg = legs[lid]
            rest = d.get("rest_ticket") or 0
            comment = f"to #{rest}" if rest else ("[sl]" if op == "sl" else "[tp]" if op == "tp" else "")
            rec = {"ticket": leg["ticket"], "sym": leg["sym"], "type": leg["otype"], "lots": d["lots"],
                   "open_price": leg["price"], "close_price": d["price"],
                   "close_time": d["server_time"], "magic": d["magic"], "comment": comment}
            if leg.get("group"):
                rec["group"] = f"{sid}/{leg['group']}"
            self.closed.append(rec)
            if rest:
                leg["ticket"] = rest
                leg["lots"] = round(leg["lots"] - d["lots"], 8)
            else:
                legs.pop(lid)
                self.retired.setdefault(sid, set()).add(lid)
        elif op == "delete":
            legs.pop(lid, None)
        self.fills = ([{"at": at, "strategy": sid, **{k: d.get(k) for k in (
            "op", "leg_id", "ticket", "side", "lots", "price", "sl", "tp", "quote", "signal_price")}}]
                      + self.fills)[:MAX_FILLS_SHOWN]

    # ── 給紙上 RiskBook.observe 的「券商快照」：紙上持倉與已平倉，帳戶與報價照真實 EA 快照 ──
    def synthetic_book(self, book: dict, magic_of: dict) -> dict:
        orders = []
        for sid in sorted(self.legs):
            for lid, leg in sorted(self.legs[sid].items()):
                orders.append({"ticket": leg["ticket"], "sym": leg["sym"], "type": leg["otype"], "lots": leg["lots"],
                               "open_price": leg["price"], "sl": leg["sl"], "tp": leg["tp"],
                               "magic": magic_of.get(sid, 0), "comment": f"paper:{lid}", "open_time": leg.get("opened_at")})
        return {**book, "orders": orders, "closed": list(self.closed)}
