"""模擬券商 + 模擬下單 EA（Python 版 FxOrderEA，經真 HTTP 對接真網關）。只用於離線測試與演練。

SimBroker：MT4 式票據（市價單、四種掛單、部分平倉換票「from #…」、止損止盈觸發、掛單觸發），券商限制
（最小止損距離、凍結區間、手數步長／最小／最大），兩種規則：hedging（可對沖、無先進先出）與 fifo（禁止對沖
149、先進先出 150），以及故障：重報價 138、伺服器忙 4。

SimOrderEA：照 mt4/FxOrderEA.mq4 的邏輯逐步執行（每次 on_timer() = EA 的一次 OnTimer）：
帳戶守衛、cid 去重（MQL4/Files 持久化清單 + 訂單註釋掃描）、not_after 期限、只對 138/4/146/135/136 重試、
不擅自改價改量、結果未被 acked 就重發、每次執行後推快照。

SimLink：EA 與網關之間的傳輸，可注入故障：斷網、丟回應（請求已到網關）、重複送達、延遲送達、慢回應、
EA 重啟（記憶體丟失，可選連檔案一起丟）。
"""
from __future__ import annotations

import http.client
import json
import secrets
from dataclasses import dataclass, field

ERR_NO_RESULT, ERR_SERVER_BUSY, ERR_INVALID_PRICE, ERR_INVALID_STOPS = 1, 4, 129, 130
ERR_INVALID_VOLUME, ERR_PRICE_CHANGED, ERR_REQUOTE, ERR_FROZEN = 131, 135, 138, 145
ERR_CONTEXT_BUSY, ERR_HEDGE, ERR_FIFO, ERR_INVALID_TICKET = 146, 149, 150, 4108
RETRY_CODES = (ERR_SERVER_BUSY, ERR_PRICE_CHANGED, 136, ERR_REQUOTE, ERR_CONTEXT_BUSY)
EA_GUARD, EA_EXPIRED, EA_SYMBOL, EA_VOLUME, EA_STOPS, EA_NOTRADE, EA_TICKET = -1, -2, -3, -4, -5, -6, -7
EA_ACCT = -8                  # 2.04：指令的 acct 與當下登入的帳號不符（帳戶已切換）


class Clock:
    def __init__(self, t: float = 1_796_000_000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float):
        self.t += s


def _lots_ok(lots, si):
    k = lots / si["lot_step"]
    return si["lot_min"] - 1e-9 <= lots <= si["lot_max"] + 1e-9 and abs(k - round(k)) < 1e-6


class SimBroker:
    def __init__(self, clock: Clock, *, hedging=True, fifo=False, login=52147990, server="FXCM-USDDemo02",
                 trade_mode="demo", company="FXCM", stop_level=10, freeze_level=0):
        self.clock = clock
        self.hedging, self.fifo = hedging, fifo
        self.login, self.server, self.trade_mode, self.company = login, server, trade_mode, company
        self.offset = 7200
        self.symbols = {
            "EURUSD": {"digits": 5, "point": 0.00001, "bid": 1.08000, "ask": 1.08010, "stop_level": stop_level,
                       "freeze_level": freeze_level, "lot_step": 0.01, "lot_min": 0.01, "lot_max": 50.0,
                       "trade_allowed": True},
            "XAUUSD": {"digits": 2, "point": 0.01, "bid": 2000.00, "ask": 2000.30, "stop_level": 50,
                       "freeze_level": 0, "lot_step": 0.01, "lot_min": 0.01, "lot_max": 50.0, "trade_allowed": True},
        }
        self.contract = {"EURUSD": 100000.0, "XAUUSD": 100.0}      # MODE_LOTSIZE
        self.commission_per_lot = 0.0                                 # 每手每邊佣金（帳戶幣，記成負數）
        self.swap = 0.0                                               # 每張平倉記錄的隔夜利息（測試注入）
        self.orders: dict[int, dict] = {}
        self.history: list[dict] = []
        self.next_ticket = 70000001
        self.faults = {"requote": 0, "busy": 0, "ghost": 0}   # ghost：單已下但回報伺服器忙（含糊錯誤）
        self.reject_tickets: dict[int, int] = {}      # 票據 → 改單／平倉／撤單一律回這個錯誤碼（休市 132、凍結 145…）
        self.rest_format = "from #{t}"                # 部分平倉後剩餘票的註釋（有的券商格式不同）
        self.balance = 10000.0
        self.sends = []                   # 每次成功的 OrderSend（測重複下單用）

    def server_time(self) -> int:
        return int(self.clock()) + self.offset

    # ── 故障 ───────────────────────────────────────────
    def _fault(self):
        for k, code in (("busy", ERR_SERVER_BUSY), ("requote", ERR_REQUOTE)):
            if self.faults[k] > 0:
                self.faults[k] -= 1
                return code
        return 0

    def _stops_ok(self, otype, open_px, sl, tp, si):
        d = si["stop_level"] * si["point"]
        buy = otype in (0, 2, 4)
        ref_sl = si["bid"] if otype == 0 else si["ask"] if otype == 1 else open_px
        if sl and (sl > ref_sl - d + 1e-12 if buy else sl < ref_sl + d - 1e-12):
            return False
        if tp and (tp < ref_sl + d - 1e-12 if buy else tp > ref_sl - d + 1e-12):
            return False
        return True

    def _pending_ok(self, otype, price, si):
        d = si["stop_level"] * si["point"]
        b, a = si["bid"], si["ask"]
        return {2: price <= a - d, 3: price >= b + d, 4: price >= a + d, 5: price <= b - d}[otype]

    # ── 交易函數（MT4 語義）────────────────────────────
    def order_send(self, sym, otype, lots, price, slippage, sl, tp, comment, magic):
        si = self.symbols.get(sym)
        if si is None:
            return -1, 4106
        f = self._fault()
        if f:
            return -1, f
        if not _lots_ok(lots, si):
            return -1, ERR_INVALID_VOLUME
        if otype in (0, 1):
            mkt = si["ask"] if otype == 0 else si["bid"]
            if abs(price - mkt) > slippage * si["point"] + 1e-12:
                return -1, ERR_REQUOTE
            if not self.hedging and any(o["sym"] == sym and o["type"] == 1 - otype for o in self.orders.values()):
                return -1, ERR_HEDGE
            open_px = mkt
        else:
            if not self._pending_ok(otype, price, si):
                return -1, ERR_INVALID_PRICE
            open_px = price
        if not self._stops_ok(otype, open_px, sl, tp, si):
            return -1, ERR_INVALID_STOPS
        t = self.next_ticket
        self.next_ticket += 1
        self.orders[t] = {"ticket": t, "sym": sym, "type": otype, "lots": round(lots, 2), "open_price": open_px,
                          "sl": sl, "tp": tp, "magic": magic, "comment": comment[:31], "open_time": self.server_time(),
                          "seq": t}
        self.sends.append(dict(self.orders[t]))
        if self.faults["ghost"] > 0:
            self.faults["ghost"] -= 1
            return -1, ERR_SERVER_BUSY
        return t, 0

    def _frozen(self, o, si):
        d = si["freeze_level"] * si["point"]
        if d <= 0:
            return False
        px = si["bid"] if o["type"] in (0, 2, 4) else si["ask"]
        return any(lvl and abs(px - lvl) < d for lvl in (o["sl"], o["tp"], o["open_price"] if o["type"] > 1 else 0))

    def order_modify(self, ticket, price, sl, tp):
        o = self.orders.get(ticket)
        if o is None:
            return False, ERR_INVALID_TICKET
        si = self.symbols[o["sym"]]
        f = self._fault() or self.reject_tickets.get(ticket, 0)
        if f:
            return False, f
        p = price if o["type"] > 1 else o["open_price"]
        if abs(p - o["open_price"]) < 1e-12 and abs(sl - o["sl"]) < 1e-12 and abs(tp - o["tp"]) < 1e-12:
            return False, ERR_NO_RESULT
        if self._frozen(o, si):
            return False, ERR_FROZEN
        if o["type"] > 1 and not self._pending_ok(o["type"], p, si):
            return False, ERR_INVALID_PRICE
        if not self._stops_ok(o["type"], p, sl, tp, si):
            return False, ERR_INVALID_STOPS
        o.update(open_price=p, sl=sl, tp=tp)
        return True, 0

    def order_close(self, ticket, lots, price, slippage):
        o = self.orders.get(ticket)
        if o is None or o["type"] > 1:
            return False, ERR_INVALID_TICKET
        si = self.symbols[o["sym"]]
        f = self._fault() or self.reject_tickets.get(ticket, 0)
        if f:
            return False, f
        mkt = si["bid"] if o["type"] == 0 else si["ask"]
        if abs(price - mkt) > slippage * si["point"] + 1e-12:
            return False, ERR_REQUOTE
        if lots > o["lots"] + 1e-9 or not _lots_ok(lots, si):
            return False, ERR_INVALID_VOLUME
        rest = round(o["lots"] - lots, 2)
        if 0 < rest < si["lot_min"] - 1e-9:
            return False, ERR_INVALID_VOLUME
        if self._frozen(o, si):
            return False, ERR_FROZEN
        if self.fifo and any(x["sym"] == o["sym"] and x["type"] == o["type"] and x["seq"] < o["seq"]
                             for x in self.orders.values()):
            return False, ERR_FIFO
        self._close(o, lots, mkt, "")
        return True, 0

    def _close(self, o, lots, px, tag):
        t = o["ticket"]
        rest = round(o["lots"] - lots, 2)
        del self.orders[t]
        comment = o["comment"]
        if rest > 1e-9:
            nt = self.next_ticket
            self.next_ticket += 1
            self.orders[nt] = {**o, "ticket": nt, "lots": rest, "comment": self.rest_format.format(t=t)}
            comment = f"to #{nt}"
        side = 1 if o["type"] == 0 else -1
        profit = round((px - o["open_price"]) * side * lots * self.contract.get(o["sym"], 100000.0), 2)
        self.history.append({"ticket": t, "sym": o["sym"], "type": o["type"], "lots": round(lots, 2),
                             "open_price": o["open_price"], "close_price": px, "close_time": self.server_time(),
                             "magic": o["magic"], "comment": (comment + tag)[:31], "profit": profit,
                             "swap": self.swap, "commission": round(-2 * self.commission_per_lot * lots, 2)})

    def order_delete(self, ticket):
        o = self.orders.get(ticket)
        if o is None or o["type"] < 2:
            return False, ERR_INVALID_TICKET
        f = self._fault() or self.reject_tickets.get(ticket, 0)
        if f:
            return False, f
        if self._frozen(o, self.symbols[o["sym"]]):
            return False, ERR_FROZEN
        del self.orders[ticket]
        self.history.append({"ticket": ticket, "sym": o["sym"], "type": o["type"], "lots": o["lots"],
                             "open_price": o["open_price"], "close_price": o["open_price"],
                             "close_time": self.server_time(), "magic": o["magic"], "comment": o["comment"],
                             "profit": 0.0, "swap": 0.0, "commission": 0.0})
        return True, 0

    # ── 行情推動 ───────────────────────────────────────
    def tick(self):
        """模擬報價在跳：每次把各品種的賣價在 +0／+1／+2 個 point 之間輪轉（買價不動，不觸發止損止盈與掛單）。
        網關的組合風控以「報價多久沒跳」判斷行情陳舊；測試台每秒調用一次，凍住行情就不調用。"""
        j = (getattr(self, "_jit", 0) + 1) % 3
        for si in self.symbols.values():
            si["ask"] = round(si["ask"] + (j - getattr(self, "_jit", 0)) * si["point"], si["digits"])
        self._jit = j

    def set_price(self, sym, bid, ask=None):
        si = self.symbols[sym]
        si["bid"] = round(bid, si["digits"])
        si["ask"] = round(ask if ask is not None else bid + 10 * si["point"], si["digits"])
        self._jit = 0
        b, a = si["bid"], si["ask"]
        for o in list(self.orders.values()):
            if o["sym"] != sym:
                continue
            ty = o["type"]
            if ty > 1 and ((ty == 2 and a <= o["open_price"]) or (ty == 4 and a >= o["open_price"])
                           or (ty == 3 and b >= o["open_price"]) or (ty == 5 and b <= o["open_price"])):
                o["type"] = 0 if ty in (2, 4) else 1
                o["open_time"] = self.server_time()
            elif ty == 0 and ((o["sl"] and b <= o["sl"]) or (o["tp"] and b >= o["tp"])):
                self._close(o, o["lots"], b, "[sl]" if o["sl"] and b <= o["sl"] else "[tp]")
            elif ty == 1 and ((o["sl"] and a >= o["sl"]) or (o["tp"] and a <= o["tp"])):
                self._close(o, o["lots"], a, "[sl]" if o["sl"] and a >= o["sl"] else "[tp]")

    def manual_order(self, sym, otype, lots, magic, comment="manual"):
        """測試用：人手（或別的程式）在帳戶裡下的單，不經網關。"""
        si = self.symbols[sym]
        t = self.order_send(sym, otype, lots, si["ask"] if otype == 0 else si["bid"], 0, 0.0, 0.0, comment, magic)[0]
        self.sends.pop()                  # sends 只記經 EA 送出的單
        return t


@dataclass
class SimTerminal:
    """一個 MT4 終端：券商連線 + MQL4/Files（EA 重啟時保留）。"""
    broker: SimBroker
    files: dict = field(default_factory=dict)
    trade_allowed: bool = True
    connected: bool = True


class LinkError(Exception):
    pass


class SimLink:
    """EA ↔ 網關的 HTTP 傳輸，帶故障注入。"""

    def __init__(self, port: int, clock: Clock, token: str | None = None):
        self.port, self.clock, self.token = port, clock, token
        self.partition = False
        self.drop_response: dict[str, int] = {}
        self.duplicate: dict[str, int] = {}
        self.delay_request: dict[str, float] = {}
        self.slow_response: dict[str, float] = {}
        self.log: list[tuple] = []

    def _raw(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["X-FX-Bridge-Token"] = self.token
        try:
            conn.request("POST", path, body=body, headers=headers)
            r = conn.getresponse()
            return r.status, json.loads(r.read() or b"{}")
        finally:
            conn.close()

    @staticmethod
    def _take(d, kind):
        if d.get(kind, 0) > 0:
            v = d[kind]
            if isinstance(v, int):
                d[kind] = v - 1
            else:
                d.pop(kind)
            return v
        return 0

    def post(self, kind, obj):
        path = f"/bridge/v2/{kind}"
        if self.partition:
            self.log.append((kind, "partition"))
            raise LinkError("partition")
        delay = self.delay_request.pop(kind, 0)
        if delay:
            self.clock.advance(delay)
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        status, resp = self._raw(path, body)
        if self._take(self.duplicate, kind):
            status, resp = self._raw(path, body)
            self.log.append((kind, "duplicate"))
        if self._take(self.drop_response, kind):
            self.log.append((kind, "dropped"))
            raise LinkError("response dropped")
        slow = self.slow_response.pop(kind, 0)
        if slow:
            self.clock.advance(slow)
        self.log.append((kind, status))
        return status, resp


class SimOrderEA:
    """Python 版 FxOrderEA（同一套規則；MQ4 源碼裡逐條對應的函數名寫在注釋）。"""

    VERSION = "2.01-sim"
    PNL_KEYS = ("profit", "swap", "commission")
    CONTRACT_KEYS = ("lot_size", "tick_size", "tick_value")
    DONE_FILE = "FxOrderEA_done.csv"

    def __init__(self, terminal: SimTerminal, link: SimLink, clock: Clock, *, login=52147990,
                 server="FXCM-USDDemo02", slippage=3, max_retries=3, book_s=5.0, max_cmds=1, guard="account"):
        self.t, self.link, self.clock = terminal, link, clock
        self.inp_login, self.inp_server = login, server
        self.guard = guard                # account：只許輸入參數的模擬帳號；host（2.04）：跟隨當下登入的帳戶
        self.slippage, self.max_retries, self.book_s, self.max_cmds = slippage, max_retries, book_s, max_cmds
        self.boot = secrets.token_hex(8)
        self.done: dict[str, dict] = {}
        self.unacked: list[dict] = []
        self.last_book = None
        self.need_book = "init"
        self.executions = 0
        self.legacy = False               # True ⟹ 照 2.00 版 EA：品種沒有合約欄、已平倉記錄沒有券商盈虧三欄
        self._load_done()

    @property
    def b(self) -> SimBroker:
        return self.t.broker

    @property
    def done_file(self) -> str:                       # DoneFile()：host 模式按當下帳號各一份
        return f"FxOrderEA_done_{self.b.login}.csv" if self.guard == "host" else self.DONE_FILE

    # LoadDone / SaveDone：MQL4/Files 裡一行一個 cid
    def _load_done(self):
        for line in self.t.files.get(self.done_file, []):
            cid, status, err, ticket = line.split(",")
            self.done[cid] = {"cid": cid, "status": status, "err": int(err), "ticket": int(ticket)}

    def _save_done(self, r):
        name = self.done_file
        self.t.files.setdefault(name, []).append(f"{r['cid']},{r['status']},{r['err']},{r['ticket']}")
        self.t.files[name] = self.t.files[name][-500:]

    def gmt(self) -> int:
        return int(self.clock())

    def guard_ok(self) -> bool:                       # GuardOk()
        b = self.b
        if self.guard == "host":
            return b.login > 0 and self.t.connected
        return b.trade_mode == "demo" and b.login == self.inp_login and b.server == self.inp_server

    def envelope(self):
        b = self.b
        return {"proto": 2, "ea": self.VERSION, "source": {"server": b.server, "company": b.company},
                "times": {"server": b.server_time(), "gmt": self.gmt(), "local": self.gmt() + 8 * 3600},
                "account": {"login": b.login, "trade_mode": b.trade_mode, "currency": "USD"}, "boot": self.boot}

    def book(self, reason):                           # BuildBook()
        b = self.b
        return {**self.envelope(), "reason": reason,
                "terminal": {"connected": self.t.connected, "trade_allowed": self.t.trade_allowed,
                             "guard_ok": self.guard_ok()},
                "funds": {"balance": b.balance, "equity": b.balance, "margin": 0.0, "free_margin": b.balance,
                          "leverage": 100},
                "symbols": [self._sym_info(k, v) for k, v in b.symbols.items()],
                "orders": [{k: o[k] for k in ("ticket", "sym", "type", "lots", "open_price", "sl", "tp", "magic",
                                              "comment", "open_time")} for o in b.orders.values()],
                "closed": [{k: v for k, v in h.items() if not (self.legacy and k in self.PNL_KEYS)}
                           for h in b.history if h["magic"] != 0][-200:],
                "done": [{"cid": d["cid"], "status": d["status"], "err": d["err"], "ticket": d["ticket"]}
                         for d in list(self.done.values())[-500:]]}

    def _sym_info(self, k, v):
        out = {"sym": k, **v}
        if not self.legacy:               # MODE_LOTSIZE／MODE_TICKSIZE／MODE_TICKVALUE（計價幣 = 美元 ⟹ 合約 × 最小變動）
            lot = self.b.contract.get(k, 0.0)
            out.update(lot_size=lot, tick_size=v["point"], tick_value=round(lot * v["point"], 8))
        return out

    def _post(self, kind, obj):
        try:
            return self.link.post(kind, obj)
        except LinkError:
            return None, None

    def send_book(self, reason):
        st, _ = self._post("book", self.book(reason))
        if st == 200:
            self.last_book = self.clock()
            self.need_book = None
        else:
            self.need_book = "reconnect"
        return st

    def flush_results(self):
        if not self.unacked:
            return
        st, resp = self._post("results", {**self.envelope(), "results": self.unacked[:50]})
        if st == 200:
            acked = set(resp.get("acked") or [])
            self.unacked = [r for r in self.unacked if r["cid"] not in acked]

    def on_timer(self):                               # OnTimer()
        if self.need_book:
            self.send_book(self.need_book)
        self.flush_results()
        acted = False
        if self.guard_ok() and self.t.trade_allowed:
            st, resp = self._post("commands", {**self.envelope(), "max": self.max_cmds})
            if st == 200:
                for cmd in resp.get("commands") or []:
                    r = self.execute(cmd)
                    self.unacked.append(r)
                    acted = True
        if acted:
            self.flush_results()
            self.send_book("action")
        elif self.last_book is None or self.clock() - self.last_book >= self.book_s:
            self.send_book("periodic" if self.last_book else "init")

    # ── 執行（ExecuteCommand）─────────────────────────
    def _result(self, cmd, status, err, msg="", ticket=0, rest=0, price=0.0, lots=0.0):
        return {"cid": cmd["cid"], "op": cmd["op"], "status": status, "err": err, "msg": msg, "ticket": ticket,
                "rest_ticket": rest, "price": price, "lots": lots, "at": self.b.server_time()}

    def execute(self, cmd):
        cid = cmd["cid"]
        if cid in self.done:
            d = self.done[cid]
            return self._result(cmd, d["status"], d["err"], "重複的指令：回報上次結果", d["ticket"])
        r = self._execute(cmd)
        self.done[cid] = {"cid": cid, "status": r["status"], "err": r["err"], "ticket": r["ticket"]}
        self._save_done(r)
        return r

    def _execute(self, cmd):
        b, cid = self.b, cmd["cid"]
        if self.gmt() > cmd["not_after"]:
            return self._result(cmd, "expired", EA_EXPIRED, "已過 not_after，不執行")
        if not self.guard_ok():
            return self._result(cmd, "rejected", EA_GUARD, "帳戶守衛未通過")
        if cmd.get("acct") is not None and int(cmd["acct"]) != b.login:
            return self._result(cmd, "rejected", EA_ACCT, f"帳戶已切換（指令給 {cmd['acct']}）")
        si = b.symbols.get(cmd["sym"])
        if si is None:
            return self._result(cmd, "rejected", EA_SYMBOL, "品種不存在")
        op = cmd["op"]
        if op in ("open", "pending"):
            for o in list(b.orders.values()) + b.history:     # 崩潰後的去重：訂單註釋帶 cid
                if cid in o["comment"]:
                    return self._result(cmd, "done", 0, "訂單註釋已有此 cid", o["ticket"], 0, o["open_price"], o["lots"])
            if not _lots_ok(cmd["lots"], si):
                return self._result(cmd, "rejected", EA_VOLUME, "手數不合券商步長／上下限（EA 不擅自改量）")
        self.executions += 1
        for attempt in range(self.max_retries + 1):
            if attempt and op in ("open", "pending"):         # 含糊錯誤後重試前重掃註釋（同 EA 2.01）
                hit = next((o for o in list(b.orders.values()) + b.history if cid in o["comment"]), None)
                if hit is not None:
                    return self._result(cmd, "done", 0, "重試前發現訂單註釋已有此 cid", hit["ticket"], 0,
                                        hit["open_price"], hit["lots"])
            if op == "open":
                px = si["ask"] if cmd["type"] == 0 else si["bid"]
                t, err = b.order_send(cmd["sym"], cmd["type"], cmd["lots"], px, self.slippage, cmd["sl"], cmd["tp"],
                                      cmd["comment"], cmd["magic"])
                if t > 0:
                    o = b.orders[t]
                    return self._result(cmd, "done", 0, "", t, 0, o["open_price"], o["lots"])
            elif op == "pending":
                t, err = b.order_send(cmd["sym"], cmd["type"], cmd["lots"], cmd["price"], 0, cmd["sl"], cmd["tp"],
                                      cmd["comment"], cmd["magic"])
                if t > 0:
                    return self._result(cmd, "done", 0, "", t, 0, cmd["price"], cmd["lots"])
            elif op == "modify":
                o = b.orders.get(cmd["ticket"])
                if o is None:
                    return self._result(cmd, "rejected", EA_TICKET, "票據不存在")
                price = cmd["price"] if o["type"] > 1 else o["open_price"]
                ok, err = b.order_modify(cmd["ticket"], price, cmd["sl"], cmd["tp"])
                if ok or err == ERR_NO_RESULT:
                    return self._result(cmd, "done", 0, "無變化" if err else "", cmd["ticket"])
            elif op == "close":
                o = b.orders.get(cmd["ticket"])
                if o is None:
                    return self._result(cmd, "rejected", EA_TICKET, "票據不存在")
                px = si["bid"] if o["type"] == 0 else si["ask"]
                ok, err = b.order_close(cmd["ticket"], cmd["lots"], px, self.slippage)
                if ok:
                    rest = next((x["ticket"] for x in b.orders.values() if x["comment"] == f"from #{cmd['ticket']}"), 0)
                    return self._result(cmd, "done", 0, "", cmd["ticket"], rest, px, cmd["lots"])
            elif op == "delete":
                ok, err = b.order_delete(cmd["ticket"])
                if ok:
                    return self._result(cmd, "done", 0, "", cmd["ticket"])
            else:
                return self._result(cmd, "rejected", EA_NOTRADE, "未知 op")
            if err not in RETRY_CODES:
                return self._result(cmd, "rejected", err, f"券商錯誤 {err}")
        return self._result(cmd, "rejected", err, f"重試 {self.max_retries} 次仍是 {err}")
