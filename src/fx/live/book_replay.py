"""目標持倉單序列的逐分鐘重放（M1 級模擬券商）：驗證「引擎狀態 → 目標持倉單 → 補差 → 券商端執行」整條鏈。

用途：fx-next 的掛單、分批止盈、加倉在目標裡表達之後，執行出來的交易要與同一段數據上的離線回測逐筆一致。
這裡不經 HTTP、不經 EA：每一分鐘用網關同一個補差函數（diff.plan，含重錨、分批、oco、到期）算動作，按該分鐘
開市價執行；分鐘內的觸發照引擎口徑用 M1 的高低價（多單看買價、空單看賣價；掛單看賣價／買價）：

- 判定根 B 的目標（引擎重跑到 m_B）在 m_B 收盤後才有 ⟹ 從 m_B 的下一分鐘起生效；
- 市價開倉、平倉、改單、掛單：生效那一分鐘的開市價（多單開倉賣價、平倉買價；空單相反）；
- 掛單觸發：買入停損 賣價高 ≥ 價 ⟹ 成交於 max(價, 賣價開)；賣出停損 買價低 ≤ 價 ⟹ min(價, 買價開)；限價鏡像；
- 止損先於止盈（同一分鐘都觸及時記止損，與引擎「同根先算止蝕」一致）；成交於 min(止損, 開市) 等不利價；
- 成交那一分鐘起就檢查止損止盈（與引擎 stop_order 同一保守口徑）。

券商端的已平倉 leg 記為退役（與網關一樣：目標還列著它也不重開）。手數用固定基準 1.0（分批各段按比例），只看
進出場時刻與價位，不算錢。

ask_floor：與引擎「正常檔」同一報價口徑——賣價四價一律取 max(資料賣價, 買價 + 正常點差)（上游 buy_side_bars，
T85）。對照離線回測時給上游品種檔的正常點差，兩邊看的是同一份報價；不給 ⟹ 照資料原值（實盤券商口徑）。
"""
from __future__ import annotations

import pandas as pd

from .diff import plan as plan_diff

QUOTE = ("bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close")


def _main_of(lid: str) -> str:
    return lid.split(":", 1)[0].split(".p", 1)[0]


class Replay:
    def __init__(self, symbol: str, *, digits: int, point: float, lot_step=0.01, lot_min=0.01, base_lots=1.0):
        self.symbol, self.digits, self.point = symbol, digits, point
        self.lot_step, self.lot_min, self.base_lots = lot_step, lot_min, base_lots
        self.legs: dict[str, dict] = {}
        self.retired: set[str] = set()
        self.fills: list[dict] = []               # 每一次成交（開、觸發、平、止損、止盈）
        self.next_ticket = 1
        self.target = None

    def _si(self, q):
        return {"sym": self.symbol, "digits": self.digits, "point": self.point, "bid": q["bid_open"],
                "ask": q["ask_open"], "lot_step": self.lot_step, "lot_min": self.lot_min, "lot_max": 1000.0}

    def _rec(self, t, op, lid, price, **kw):
        self.fills.append({"time": t, "op": op, "leg_id": lid, "main": _main_of(lid), "price": float(price), **kw})

    def _close(self, t, lid, price, op):
        leg = self.legs.pop(lid)
        self.retired.add(lid)
        self._rec(t, op, lid, price, side=leg["side"], lots=leg["lots"], entry=leg["price"])

    def _execute(self, t, q, actions):
        si = self._si(q)
        for a in actions:
            lid = a["leg_id"]
            if a["action"] == "open":
                px = si["ask"] if a["side"] == "long" else si["bid"]
                self.legs[lid] = {"ticket": self.next_ticket, "kind": "position", "sym": self.symbol,
                                  "side": a["side"], "otype": a["type"], "lots": a["lots"], "price": px,
                                  "sl": a["sl"], "tp": a["tp"], "base": a.get("base", a["lots"]),
                                  **{k: a[k] for k in ("group", "anchor") if a.get(k) is not None}}
                self.next_ticket += 1
                self._rec(t, "open", lid, px, side=a["side"], lots=a["lots"])
            elif a["action"] == "pending":
                self.legs[lid] = {"ticket": self.next_ticket, "kind": "pending", "sym": self.symbol,
                                  "side": a["side"], "otype": a["type"], "lots": a["lots"], "price": a["price"],
                                  "sl": a["sl"], "tp": a["tp"], "base": a.get("base", a["lots"]),
                                  **{k: a[k] for k in ("group", "anchor") if a.get(k) is not None}}
                self.next_ticket += 1
            elif a["action"] in ("modify", "reanchor"):
                leg = self.legs[lid]
                leg.update(sl=a["sl"], tp=a["tp"])
                if leg["kind"] == "pending" and a["price"]:
                    leg["price"] = a["price"]
                if a["action"] == "reanchor":
                    self._rec(t, "reanchor", lid, leg["price"], sl=a["sl"], tp=a["tp"])
            elif a["action"] == "close":
                leg = self.legs[lid]
                px = si["bid"] if leg["side"] == "long" else si["ask"]
                if a.get("partial") and leg["lots"] - a["lots"] > 1e-9:
                    leg["lots"] = round(leg["lots"] - a["lots"], 8)
                    self._rec(t, "partial", lid, px, side=leg["side"], lots=a["lots"], entry=leg["price"])
                else:
                    self._close(t, lid, px, "close")
            elif a["action"] == "delete":
                self.legs.pop(lid, None)

    def _intrabar(self, t, q):
        for lid in sorted(self.legs):
            leg = self.legs.get(lid)
            if leg is None:
                continue
            long = leg["side"] == "long"
            if leg["kind"] == "pending":
                px, ty = leg["price"], leg["otype"]
                hit = None
                if ty == 4 and q["ask_high"] >= px:
                    hit = max(px, q["ask_open"])
                elif ty == 5 and q["bid_low"] <= px:
                    hit = min(px, q["bid_open"])
                elif ty == 2 and q["ask_low"] <= px:
                    hit = min(px, q["ask_open"])
                elif ty == 3 and q["bid_high"] >= px:
                    hit = max(px, q["bid_open"])
                if hit is None:
                    continue
                leg.update(kind="position", otype=0 if long else 1, price=hit)
                self._rec(t, "trigger", lid, hit, side=leg["side"], lots=leg["lots"], order_price=px)
            sl, tp = leg["sl"] or 0.0, leg["tp"] or 0.0
            if long:
                if sl and q["bid_low"] <= sl:
                    self._close(t, lid, min(sl, q["bid_open"]), "sl")
                elif tp and q["bid_high"] >= tp:
                    self._close(t, lid, max(tp, q["bid_open"]), "tp")
            else:
                if sl and q["ask_high"] >= sl:
                    self._close(t, lid, max(sl, q["ask_open"]), "sl")
                elif tp and q["ask_low"] <= tp:
                    self._close(t, lid, min(tp, q["ask_open"]), "tp")

    def step(self, t: pd.Timestamp, q: dict, book: dict | None = None):
        if book is not None:
            self.target = book
        if self.target is not None and self.target["status"] == "ok":
            si = self._si(q)
            for _ in range(20):
                actions, _notes = plan_diff(self.target, self.legs, self.retired, {self.symbol: si},
                                            {self.symbol: self.symbol}, self.base_lots, False,
                                            now=t.timestamp())
                if not actions:
                    break
                self._execute(t, q, actions[:1])
        self._intrabar(t, q)


def replay(books: list[dict], bars: pd.DataFrame, through_of: dict, *, symbol: str, digits: int, point: float,
           start=None, ask_floor: float | None = None) -> Replay:
    """books：目標序列；through_of：as_of_bar（ISO）→ 重跑到的分鐘（紀元分鐘）；bars：M1（time + 報價欄）。"""
    eff = {}
    for b in books:
        m = through_of.get(b["as_of_bar"])
        if m is not None:
            eff[int(m) + 1] = b                       # 重跑到 m_B 的目標從下一分鐘起生效
    r = Replay(symbol, digits=digits, point=point)
    frame = bars if start is None else bars[bars["time"] >= pd.Timestamp(start)]
    minutes = (pd.to_datetime(frame["time"], utc=True).astype("int64") // 60_000_000_000).to_numpy()
    cols = {c: frame[c].to_numpy("float64") for c in QUOTE}
    if ask_floor:
        import numpy as np
        for f in ("open", "high", "low", "close"):
            cols["ask_" + f] = np.maximum(cols["ask_" + f], np.round(cols["bid_" + f] + float(ask_floor), 10))
    for k, m in enumerate(minutes):
        q = {c: float(cols[c][k]) for c in QUOTE}
        if any(v != v for v in q.values()):           # 無報價分鐘
            continue
        r.step(pd.Timestamp(int(m) * 60, unit="s", tz="UTC"), q, eff.get(int(m)))
    return r


def executed_trades(r: Replay) -> list[dict]:
    """按主倉把成交併成交易：入場（主倉第一次成交）、各段出場、加倉次數。"""
    out: dict[str, dict] = {}
    for f in r.fills:
        main = f["main"]
        tr = out.setdefault(main, {"main": main, "entry_time": None, "entry_price": None, "side": None,
                                   "exits": [], "adds": set(), "reanchors": 0})
        is_add = ".p" in f["leg_id"]
        if f["op"] in ("open", "trigger"):
            if is_add:
                tr["adds"].add(f["leg_id"].split(":", 1)[0])
            elif tr["entry_time"] is None:
                tr.update(entry_time=f["time"], entry_price=f["price"], side=f["side"])
        elif f["op"] == "reanchor":
            tr["reanchors"] += 1
        elif not is_add:
            same = next((e for e in tr["exits"] if e["time"] == f["time"] and e["op"] == f["op"]), None)
            if same is not None:                      # 分批各段同一分鐘同一原因出場（例如整筆止損）＝一次出場
                same["lots"] = round(same["lots"] + f["lots"], 8)
                same["legs"].append(f["leg_id"])
                continue
            tr["exits"].append({"time": f["time"], "price": f["price"], "op": f["op"], "leg_id": f["leg_id"],
                                "lots": f["lots"], "legs": [f["leg_id"]]})
    rows = []
    still = {_main_of(lid) for lid in r.legs if r.legs[lid]["kind"] == "position"}
    for tr in out.values():
        if tr["entry_time"] is None:
            continue
        rows.append({**tr, "adds": len(tr["adds"]), "open": tr["main"] in still})
    return sorted(rows, key=lambda x: x["entry_time"])


def offline_trades(run: dict, go_live) -> list[dict]:
    """離線回測（fx_next_backend 的 run）→ 對照用的交易：入場、各次出場（時刻、價、比例、原因）、加倉次數。"""
    out = []
    for t in run["trades"]:
        row = dict(zip(run["columns"], t["row"]))
        entry = pd.Timestamp(row["入場時間"])
        if entry < pd.Timestamp(go_live):
            continue
        exits = [{"time": pd.Timestamp(row[f"出場{n}時間"]), "price": float(row[f"出場{n}價"]),
                  "fraction": float(row[f"出場{n}比例"]), "reason": row[f"出場{n}原因"]}
                 for n in range(1, 5) if row.get(f"出場{n}時間")]
        out.append({"entry_time": entry, "side": "long" if row["方向"] == "long" else "short",
                    "entry_price": float(row["入場價"]), "exits": exits,
                    "adds": len(t.get("pyramid_legs") or [])})
    return out


def compare(offline: list[dict], replayed: list[dict], *, timeframe: str, cutoff) -> dict:
    """逐筆：同方向、入場在同一根判定 K 線（或晚一根以內）配對；比加倉次數、分批出場段數、最後出場的判定 K 線、
    進出場價差。cutoff 之後才出場（離線算「期末仍持有」剔除）的不比出場。"""
    from .fx_next_lane import bucket_end

    def bar(t):
        return bucket_end(int(pd.Timestamp(t).timestamp() // 60), timeframe)

    size = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}[timeframe]
    free = list(replayed)
    rows = []
    for o in offline:
        hit = next((r for r in free if r["side"] == o["side"] and 0 <= bar(r["entry_time"]) - bar(o["entry_time"])
                    <= size), None)
        if hit is None:
            rows.append({"offline": o, "replayed": None, "ok": False, "why": ["回放沒有這筆"]})
            continue
        free.remove(hit)
        why = []
        if bar(hit["entry_time"]) != bar(o["entry_time"]):
            why.append("入場晚一根判定 K 線")
        if hit["adds"] != o["adds"]:
            why.append(f"加倉次數 {hit['adds']}≠{o['adds']}")
        closed_o = [e for e in o["exits"] if e["time"] <= pd.Timestamp(cutoff)]
        if closed_o and hit["exits"]:
            if bar(hit["exits"][-1]["time"]) != bar(closed_o[-1]["time"]):
                why.append("最後出場的判定 K 線不同")
            if len(hit["exits"]) != len(closed_o):
                why.append(f"出場段數 {len(hit['exits'])}≠{len(closed_o)}")
        elif closed_o != [] or hit["exits"] != []:
            why.append("只有一邊已出場")
        rows.append({"offline": o, "replayed": hit, "ok": not why, "why": why,
                     "entry_diff": abs(hit["entry_price"] - o["entry_price"]),
                     "exit_diffs": [abs(a["price"] - b["price"]) for a, b in zip(hit["exits"], closed_o)]})
    for r in free:
        rows.append({"offline": None, "replayed": r, "ok": False, "why": ["只有回放有這筆"]})
    return {"rows": rows, "ok": all(r["ok"] for r in rows), "matched": sum(r["ok"] for r in rows),
            "offline": len(offline), "replayed": len(replayed)}
