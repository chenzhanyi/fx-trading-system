"""券商規則探測（實盤並軌 P3 第一步；裁定第 3 項）：同品種能否同時持多空兩張票（對沖）、平倉是否須先進先出。

只在模擬帳戶上跑（與網關同一套閘門：總開關、帳戶白名單、IsDemo、EA 守衛），每張 0.01 手，兩個專用 magic：

1. 開多（magic A）→ 開空（magic B）。空單被拒且錯誤 149 ⟹ 禁止對沖。
2. 兩張都在 ⟹ 先平較新的空單、再平較舊的多單（記錄是否被拒）。
3. 先進先出：開多（A，較舊）→ 再開多（B，較新）→ 先平較新的那張。錯誤 150 ⟹ 要求先進先出；
   之後平較舊的，若較新的仍在再平它。
4. 收尾：快照裡凡是兩個探測 magic 的票據全部平掉／撤掉，確認歸零。

結果寫成 ``config/broker_rules/<服務器>.json``（入庫格式，schema fx.broker_probe v1）。
mode：hedging（允許對沖且無先進先出）/ netting（禁止對沖或要求先進先出）/ inconclusive（其他錯誤）。
網關只在 mode=hedging 時路由；其他一律拒絕（fail closed），淨額模式待探測後再設計。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .gateway import PROBE, TERMINAL, broker_rules_path
from .journal import iso

PIP = {5: 0.0001, 3: 0.01, 2: 0.1, 4: 0.0001}


class ProbeRunner:
    STEPS = ("h_long", "h_short", "h_close_new", "h_close_old", "f_old", "f_new", "f_close_new", "f_close_old",
             "f_close_new_again", "cleanup")

    def __init__(self, gw, *, out: Path | None = None, lots: float = 0.01):
        self.gw = gw
        self.cfg = gw.cfg
        self.out = Path(out) if out else broker_rules_path(self.cfg)
        self.lots = lots
        self.seq = int(gw.now())
        self.idx = 0
        self.tickets: dict[str, int] = {}
        self.records: list[dict] = []
        self.current: str | None = None       # 正在等回執的 cid
        self.started = False
        self.aborted: str | None = None
        self.finished = False
        self.result_mode: str | None = None
        self.result: dict | None = None
        self.cleanup_rounds = 0

    # ── 驅動 ───────────────────────────────────────────
    def step(self):
        gw = self.gw
        if self.finished or gw.book is None:
            return
        if gw.send_gates():
            return
        if self.current is not None:
            cmd = gw.commands[self.current]
            if cmd["state"] not in TERMINAL:
                return
            if gw.last_effect.get(PROBE, 0) >= gw.book_at:
                return                               # 等反映這個動作的新快照
            self._record(cmd)
            self.current = None
            if cmd["state"] == "lost":
                self.aborted = self.aborted or f"{cmd['leg_id']} 指令狀態不明後確認未執行；轉收尾"
                self.idx = self.STEPS.index("cleanup")
            elif self.STEPS[self.idx] != "cleanup":
                self.idx += 1
        if not self.started:
            self.started = True
            left = self._probe_orders()
            if left:
                self.aborted = f"開始前帳戶裡已有探測 magic 的票據 {[o['ticket'] for o in left]}；只做收尾"
                self.idx = self.STEPS.index("cleanup")
        while not self.finished and self.current is None:
            name = self.STEPS[self.idx]
            action = getattr(self, "_s_" + name)()
            if action is None:
                if name == "cleanup":
                    self._finish()
                    return
                self.idx += 1
                continue
            magic = action.pop("magic")
            cid = gw._issue(None, action, seq=self.seq, sid=PROBE, magic=magic)
            if cid is None:
                self.aborted = self.aborted or f"{name} 無法發出（重試次數用盡）"
                self._finish()
                return
            self.current = cid

    # ── 步驟 ───────────────────────────────────────────
    def _sym(self):
        brk = self.cfg.broker_symbol(self.cfg.probe_symbol)
        return next(s for s in self.gw.book["symbols"] if s["sym"] == brk)

    def _open(self, leg, side, magic):
        s = self._sym()
        pip = PIP.get(s["digits"], 10 * s["point"])
        sl = round(s["bid"] - 100 * pip, s["digits"]) if side == "long" else round(s["ask"] + 100 * pip, s["digits"])
        return {"action": "open", "leg_id": leg, "risk": "new_risk", "sym": s["sym"], "type": 0 if side == "long" else 1,
                "lots": self.lots, "price": 0.0, "sl": sl, "tp": 0.0, "ticket": 0, "side": side, "magic": magic}

    def _close(self, leg, ticket, magic, lots=None):
        o = next((o for o in self.gw.book["orders"] if o["ticket"] == ticket), None)
        if o is None:
            return None
        op = "close" if o["type"] in (0, 1) else "delete"
        return {"action": op, "leg_id": leg, "risk": "reduce", "sym": o["sym"], "type": -1,
                "lots": o["lots"] if op == "close" else 0.0, "price": 0.0, "sl": 0.0, "tp": 0.0, "ticket": ticket,
                "magic": magic}

    def _s_h_long(self):
        return self._open("h_long", "long", self.cfg.probe_magics[0])

    def _s_h_short(self):
        return self._open("h_short", "short", self.cfg.probe_magics[1]) if "h_long" in self.tickets else None

    def _s_h_close_new(self):
        t = self.tickets.get("h_short")
        return self._close("h_close_new", t, self.cfg.probe_magics[1]) if t and "h_long" in self.tickets else None

    def _s_h_close_old(self):
        t = self.tickets.get("h_long")
        return self._close("h_close_old", t, self.cfg.probe_magics[0]) if t else None

    def _s_f_old(self):
        return self._open("f_old", "long", self.cfg.probe_magics[0])

    def _s_f_new(self):
        return self._open("f_new", "long", self.cfg.probe_magics[1]) if "f_old" in self.tickets else None

    def _s_f_close_new(self):
        t = self.tickets.get("f_new")
        return self._close("f_close_new", t, self.cfg.probe_magics[1]) if t and "f_old" in self.tickets else None

    def _s_f_close_old(self):
        t = self.tickets.get("f_old")
        return self._close("f_close_old", t, self.cfg.probe_magics[0]) if t else None

    def _s_f_close_new_again(self):
        t = self.tickets.get("f_new")
        return self._close("f_close_new_again", t, self.cfg.probe_magics[1]) if t else None

    def _probe_orders(self):
        return [o for o in self.gw.book["orders"] if o["magic"] in self.cfg.probe_magics]

    def _s_cleanup(self):
        left = self._probe_orders()
        if not left or self.cleanup_rounds >= 10:
            return None
        self.cleanup_rounds += 1
        o = left[0]
        return self._close(f"cleanup{self.cleanup_rounds}", o["ticket"], o["magic"])

    # ── 記錄 ───────────────────────────────────────────
    def _record(self, cmd):
        r = cmd.get("result") or {}
        rec = {"step": cmd["leg_id"], "action": cmd["action"], "magic": cmd["magic"], "state": cmd["state"],
               "err": r.get("err"), "msg": r.get("msg"), "ticket": r.get("ticket") or cmd["ticket"] or None}
        self.records.append(rec)
        if cmd["state"] == "done":
            if cmd["action"] == "open":
                self.tickets[cmd["leg_id"]] = r["ticket"]
            elif cmd["action"] in ("close", "delete"):
                for k, v in list(self.tickets.items()):
                    if v == cmd["ticket"]:
                        if r.get("rest_ticket"):
                            self.tickets[k] = r["rest_ticket"]
                        else:
                            self.tickets.pop(k)

    def _rec(self, step):
        return next((r for r in self.records if r["step"] == step), None)

    def _finish(self):
        h = self._rec("h_short")
        hedging = None if h is None else (True if h["state"] == "done" else (False if h["err"] == 149 else None))
        f = self._rec("f_close_new")
        fifo = None if f is None else (False if f["state"] == "done" else (True if f["err"] == 150 else None))
        if hedging is False or fifo is True:
            mode = "netting"
        elif hedging is True and fifo is False:
            mode = "hedging"
        else:
            mode = "inconclusive"
        left = self._probe_orders()
        book = self.gw.book
        self.result_mode = mode
        self.result = {
            "schema": "fx.broker_probe", "schema_version": 1, "server": book["source"]["server"],
            "company": book["source"]["company"], "login": book["account"]["login"],
            "trade_mode": book["account"]["trade_mode"], "ea": book["ea"], "symbol": self._sym()["sym"],
            "lots": self.lots, "magics": list(self.cfg.probe_magics), "at": iso(self.gw.now()),
            "hedging_allowed": hedging, "fifo_enforced": fifo, "mode": mode,
            "cleanup_ok": not left, "left_tickets": [o["ticket"] for o in left], "aborted": self.aborted,
            "steps": self.records,
        }
        self.gw.journal.append(self.gw.now(), "probe_result", PROBE, None, self.result)
        self.out.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.out.with_name(f".{self.out.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(self.result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, self.out)
        if left:
            self.gw.alert(f"探測收尾後仍有票據 {self.result['left_tickets']}：請人工平倉")
        self.finished = True

    def summary(self):
        return {"finished": self.finished, "step": self.STEPS[self.idx], "records": self.records,
                "aborted": self.aborted, "mode": self.result_mode,
                "out": str(self.out) if self.finished else None}
