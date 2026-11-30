"""下單網關（實盤並軌 P3）：全帳戶唯一寫者。

輸入：各策略的目標持倉單（data/live_targets/<管道>/targets.jsonl，只讀）、下單 EA 經橋接協議 v2 推來的持倉快照。
輸出：交給下單 EA 的指令（EA 輪詢取走）。每一步先寫只追加的 SQLite 帳本，再生效；重啟時重放帳本恢復。

狀態機（每條指令）::

    queued ──送達(EA 輪詢取走)──▶ sent ──回執──▶ done / rejected / expired
       │                          │  └─期限內未回執 ⟹ 每 redeliver_s 重送同一 cid（EA 以 cid 去重）
       │                          └─期限 + 寬限 已過仍無回執 ⟹ unknown
       └─期限已過仍未送出 ⟹ lost（確定沒送出）
    unknown ──之後的 EA 快照──▶ ① cid 在 EA 已處理清單／訂單註釋 ⟹ 按快照補記結果
                               ② 都沒有 ⟹ lost（EA 不會再執行：過了 not_after 一律回報 expired）
    lost / expired ⟹ 同一動作可用新 cid 重試（attempt+1，上限 max_attempts）；open 從不盲目重送。

啟動順序：重放帳本（載入狀態，含風控狀態）→ 等第一份 EA 快照並對賬 → 才開始接受目標。
發送閘門（任一不過 ⟹ 只算不送，計劃照記帳本）：總開關、帳戶白名單（服務器 + 帳號 + 模擬帳戶 + EA 守衛）、
終端允許自動交易、券商規則探測結果為 hedging（探測模式除外）、快照新鮮。

P4 組合風控（risk_gate.py）：
- 手數：按策略的 sizing（risk ⟹ EA 回報的真實淨值 × 單筆風險% ÷ 每手風險；fixed ⟹ 固定 base_lots）；
- 每一個新增風險動作（開倉、加倉、掛單、放寬止損、掛單改價）送出前過組合閘門；減倉（全平、部分平、撤單、
  收緊止損、只改止盈）永遠放行，全停、凍結、熔斷時也一樣；
- 同一輪多策略要新增風險：按登記表 priority（小者先）、再按目標 recorded_at、再按管道名，逐一判；
  先放行的動作立刻成為在途指令，後面的策略把它當保留額度計入；
- 每次決定的完整輸入（淨值、持倉與保留、報價與報價年齡、設定與雜湊）連同結果先寫帳本，再生效；
  ``fx live gateway replay-decisions`` 用同一函數重算。

P5 紙上對照期（paper.py）：登記表 ``mode: paper`` 的策略照樣讀目標、補差、過風控（手數按真實淨值），但動作只成交在
紙上帳（當下 EA 報價），記帳本 ``paper_fill``／``paper_decision``／``paper_risk``，**從不**產生交給 EA 的指令（與總開關
無關）。紙上策略有自己的一本風控狀態：不佔、也不受真帳戶的額度、全停與日虧鎖；真帳戶的風控、對賬、票據歸屬只看
真倉策略（帶紙上策略 magic 的真票據按孤兒處理：只報告、不動、不計額度）。

掛單、分批止盈、加倉（diff.py 的 anchor／tranche／oco／parent；目標裡沒有這些鍵時一切如舊）：
- 重錨：錨定的 leg 在券商端成交後，補差產生 ``reanchor``（送給 EA 的 op 是 modify）：止損止盈按實際成交價、
  同一距離重設。不過組合閘門（風險距離不變），凍結時也送；指令記錄裡帶 ``reanchor``（成交價、距離、原止損止盈），
  與其他指令一樣以 cid 去重、可由帳本重放。
- 分批：同一部位的各段（tranche group）各自一張票、各自的止盈；開倉時整筆過一次組合閘門（意圖手數＝未開各段
  合計，倉位名額只算一個），同一版目標裡同組其餘各段沿用這次放行，不再逐段重判（重啟後由帳本重建）。
  leg 記下 group；風控把同組的票算成一個倉位、連虧把同組各段併成一筆交易（trade_closed 帶 group）。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pandas as pd

from ..bridge import protocol_v2 as P2
from ..bridge.protocol import ProtocolError
from .diff import ALLOWED_WHEN_FROZEN, plan as plan_diff
from .journal import Journal, iso
from .paper import PaperBook, triggered
from .risk_gate import (INPUT_VERSION, NEW_RISK, RISK_EVENTS, RiskBook, aggregate, consecutive_losses, digest, evaluate,
                        floating_pnl, parse_risk, registered_positions, size_base, text as risk_text)
from .routing import GatewayConfig
from .target_book import TargetBookError, decode_book

ACTIVE = ("queued", "sent", "unknown")
TERMINAL = ("done", "rejected", "expired", "lost")
PROBE = "__probe__"
STATUS_FILE = "status.json"
JOURNAL_FILE = "journal.sqlite"
MAX_ALERTS = 30
MAX_PAPER_ACTIONS = 20                  # 紙上一輪最多連續成交幾個動作（每個成交立刻生效，再重算補差）
ERR_TEXT = {149: "券商禁止對沖（ERR_TRADE_HEDGE_PROHIBITED）", 150: "券商要求先進先出（ERR_TRADE_PROHIBITED_BY_FIFO）"}


def cid_for(strategy: str, seq: int, leg: str, action: str, attempt: int) -> str:
    return hashlib.sha256(f"{strategy}|{seq}|{leg}|{action}|{attempt}".encode()).hexdigest()[:16]


def leg8(strategy: str, leg: str) -> str:
    return hashlib.sha256(f"{strategy}|{leg}".encode()).hexdigest()[:8]


def comment_for(cid: str, strategy: str, leg: str) -> str:
    return f"fx2:{cid}:{leg8(strategy, leg)}"


def read_last_book(path: Path) -> dict | None:
    """只讀地取 targets.jsonl 最後一份完整記錄（不截檔尾半行：檔案屬於生產者）。"""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - (1 << 20)))
            data = f.read()
    except OSError:
        return None
    lines = data.split(b"\n")[:-1]           # 最後一段若無換行 = 寫到一半，忽略
    if not lines:
        return None
    return decode_book(lines[-1].decode("utf-8"))


def broker_rules_path(cfg: GatewayConfig) -> Path:
    return cfg.rules_dir / f"{cfg.account.server}.json"


def load_broker_rules(cfg: GatewayConfig) -> tuple[str | None, str]:
    """(mode, 說明)。mode=hedging 才可路由；其他一律拒絕（fail closed）。"""
    p = broker_rules_path(cfg)
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        return None, f"尚無券商規則探測結果（{p.name}）；先跑 fx live gateway probe"
    except ValueError:
        return None, f"券商規則檔 {p.name} 不是有效 JSON"
    if doc.get("schema") != "fx.broker_probe" or doc.get("server") != cfg.account.server:
        return None, f"券商規則檔 {p.name} 格式或服務器不符"
    mode = doc.get("mode")
    if mode == "hedging":
        return "hedging", "探測結果：允許對沖、無先進先出"
    if mode == "netting":
        return "netting", "探測結果：禁止對沖或要求先進先出 ⟹ 需同品種淨額模式（未實現），拒絕路由"
    return mode, f"探測結果不確定（{mode}），拒絕路由"


class Gateway:
    def __init__(self, cfg: GatewayConfig, *, now=time.time, probe: bool = False):
        self.cfg = cfg
        self.now = now
        self.lock = threading.RLock()
        cfg.directory.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(cfg.directory / JOURNAL_FILE)
        self.probe_mode = probe
        # 由帳本重放得到的持久狀態
        self.legs: dict[str, dict] = {}
        self.retired: dict[str, set] = {}
        self.targets: dict[str, dict] = {}
        self.last_seq: dict[str, int] = {}
        self.commands: dict[str, dict] = {}
        self.frozen: dict[str, str] = {}
        self.plan_hash: dict[str, str] = {}
        self.group_ok: dict[tuple, int | None] = {}   # (策略, seq, 分批組, 紙上?) → 已放行整筆的風控決定
        # 易失狀態
        self.book = None
        self.book_at = None
        self.boot = None
        self.skew = 0.0
        self.reconciled_boot = None
        self.last_reconcile = None
        self.last_reconcile_result = None
        self.last_effect: dict[str, float] = {}
        self.alerts: list[dict] = []
        self.gate_reasons: list[str] = ["尚未收到 EA 快照"]
        self._gate_logged = None
        self._target_mtime: dict[str, tuple] = {}
        self._book_sig = None
        self._last_status = 0.0
        self.orphans: list[dict] = []
        self.notes: dict[str, list] = {}
        self.probe = None
        self.risk_cfg = cfg.risk if cfg.risk is not None else parse_risk(None)
        self.risk_norm = self.risk_cfg.normalized()
        self.risk_hash = digest(self.risk_norm)
        self.risk = RiskBook(self.risk_cfg)
        self.paper = PaperBook(self.risk_cfg)         # 紙上策略另有一本帳與風控狀態（P5）
        self._replay()
        self.rules_mode, self.rules_note = load_broker_rules(cfg)
        self._emit("gateway_start", None, None, {
            "send_enabled": cfg.send_enabled, "probe": probe, "account": {
                "server": cfg.account.server, "login": cfg.account.login},
            "rules": self.rules_mode, "strategies": {p: s.strategy_id for p, s in cfg.strategies.items()},
            "paper": sorted(s.strategy_id for s in cfg.paper_strategies().values()),
            "risk": {"hash": self.risk_hash, "config": self.risk_norm}})

    # 真帳戶只看真倉策略（每次現取：登記可在運行中調整）
    @property
    def live_cfg(self):
        return dataclasses.replace(self.cfg, strategies=self.cfg.live_strategies())

    @property
    def paper_cfg(self):
        return dataclasses.replace(self.cfg, strategies=self.cfg.paper_strategies())

    # ── 帳本 ───────────────────────────────────────────
    def _emit(self, kind, strategy, cid, data):
        at = self.now()
        eid = self.journal.append(at, kind, strategy, cid, data)
        self._apply({"id": eid, "at": at, "kind": kind, "strategy": strategy, "cid": cid, "data": data})
        return eid

    def _replay(self):
        for ev in self.journal.events():
            self._apply(ev)

    def _apply(self, ev):
        k, s, c, d = ev["kind"], ev["strategy"], ev["cid"], ev["data"]
        if k == "target":
            self.targets[s] = d["book"]
            self.last_seq[s] = d["book"]["seq"]
        elif k == "command":
            self.commands[c] = {**d, "cid": c, "strategy": s, "state": "queued", "issued_at": ev["at"],
                                "deliveries": 0, "last_sent_at": None, "result": None}
        elif k == "deliver":
            cmd = self.commands[c]
            cmd["state"] = "sent"
            cmd["deliveries"] += 1
            cmd["last_sent_at"] = ev["at"]
        elif k == "unknown":
            self.commands[c]["state"] = "unknown"
        elif k == "lost":
            self.commands[c]["state"] = "lost"
            self.commands[c]["lost_reason"] = d.get("reason")
        elif k == "result":
            self._apply_result(s, c, d["result"], ev["at"])
        elif k == "leg_map":
            self.legs.setdefault(s, {})[d["leg_id"]] = dict(d["leg"])
            self.retired.setdefault(s, set()).discard(d["leg_id"])
        elif k == "leg_update":
            self.legs.setdefault(s, {})[d["leg_id"]].update(d["fields"])
        elif k == "leg_gone":
            self.legs.setdefault(s, {}).pop(d["leg_id"], None)
            if d.get("retire"):
                self.retired.setdefault(s, set()).add(d["leg_id"])
        elif k == "freeze":
            self.frozen[s] = d["reason"]
        elif k == "unfreeze":
            self.frozen.pop(s, None)
        elif k == "plan":
            self.plan_hash[s] = d["hash"]
        elif k in RISK_EVENTS:
            self.risk.apply(k, s, d, ev["at"])
        elif k == "paper_fill":
            self.paper.apply(s, d, ev["at"])
        elif k == "paper_risk":
            self.paper.risk.apply(d["kind"], s, d["data"], ev["at"])
        elif k == "paper_decision":
            self.paper.risk.apply("risk_decision", s, d, ev["at"])
        if k in ("risk_decision", "paper_decision") and d["decision"]["accepted"] and (d.get("live") or d.get("paper")):
            grp = (d["inputs"].get("intent") or {}).get("group")
            if grp and d["inputs"]["action"].get("action") in ("open", "pending"):                              # 分批整筆已放行：同一版目標裡同組其餘各段沿用
                self.group_ok[(s, d["inputs"]["action"]["seq"], grp, k == "paper_decision")] = ev.get("id")

    def _apply_result(self, s, c, r, at):
        cmd = self.commands.get(c)
        if cmd is None:
            return
        cmd["state"] = r["status"]
        cmd["result"] = r
        self.last_effect[s] = at
        if r["status"] != "done" or s == PROBE:
            return
        legs = self.legs.setdefault(s, {})
        lid = cmd["leg_id"]
        a = cmd["action"]
        if a in ("open", "pending"):
            legs[lid] = {"ticket": r["ticket"], "kind": "position" if a == "open" else "pending",
                         "sym": cmd["sym"], "side": cmd["side"], "otype": cmd["type"],
                         "lots": r["lots"] or cmd["lots"], "price": r["price"] or cmd["price"],
                         "sl": cmd["sl"], "tp": cmd["tp"], "cid": c, "base": cmd.get("base")}
            for key in ("group", "anchor"):
                if cmd.get(key) is not None:
                    legs[lid][key] = cmd[key]
            self.retired.setdefault(s, set()).discard(lid)
        elif a in ("modify", "reanchor") and lid in legs:
            legs[lid].update({"sl": cmd["sl"], "tp": cmd["tp"]})
            if legs[lid]["kind"] == "pending":
                legs[lid]["price"] = cmd["price"]
        elif a == "close" and lid in legs:
            if r["rest_ticket"]:
                legs[lid]["ticket"] = r["rest_ticket"]
                legs[lid]["lots"] = round(legs[lid]["lots"] - (r["lots"] or cmd["lots"]), 8)
            else:
                legs.pop(lid)
                self.retired.setdefault(s, set()).add(lid)
        elif a == "delete":
            legs.pop(lid, None)

    def alert(self, msg, strategy=None, *, journal=True):
        rec = {"at": iso(self.now()), "strategy": strategy, "msg": msg}
        if self.alerts and self.alerts[0]["msg"] == msg and self.alerts[0]["strategy"] == strategy:
            return
        self.alerts = ([rec] + self.alerts)[:MAX_ALERTS]
        if journal:
            self.journal.append(self.now(), "alert", strategy, None, {"msg": msg})

    def freeze(self, strategy, reason):
        if strategy not in self.frozen:
            self._emit("freeze", strategy, None, {"reason": reason})
            self.alert(f"凍結新風險：{reason}", strategy)

    def unfreeze(self, strategy, by="cli"):
        with self.lock:
            if strategy in self.frozen:
                self._emit("unfreeze", strategy, None, {"by": by})

    # ── HTTP 入口 ───────────────────────────────────────
    def handle(self, path: str, body: bytes) -> tuple[int, dict]:
        kind = P2.PATHS.get(path)
        if kind is None:
            return 404, {"ok": False, "error": "沒有這個路徑"}
        try:
            obj = P2.parse_json(body)
            P2.validate(kind, obj)
        except ProtocolError as e:
            with self.lock:
                self.alert(f"拒收 {path}：{e.reason}", journal=False)
            return e.status, {"ok": False, "error": e.reason}
        with self.lock:
            self.skew = obj["times"]["gmt"] - self.now()
            out = getattr(self, "_on_" + kind)(obj)
            self.write_status()
            return 200, out

    def _on_book(self, obj):
        now = self.now()
        reconnect = (self.boot != obj["boot"] or self.book_at is None
                     or now - self.book_at > self.cfg.timing.stale_book_s)
        if self.boot is not None and self.boot != obj["boot"]:
            self.journal.append(now, "ea_restart", None, None, {"old": self.boot, "new": obj["boot"]})
        self.book, self.book_at, self.boot = obj, now, obj["boot"]
        sig = hashlib.sha256(json.dumps([obj["account"], obj["orders"]], sort_keys=True).encode()).hexdigest()
        if sig != self._book_sig:
            self._book_sig = sig
            self.journal.append(now, "book", None, None, {
                "boot": obj["boot"], "reason": obj["reason"], "account": obj["account"],
                "server": obj["source"]["server"], "funds": obj["funds"], "orders": obj["orders"]})
        self._observe_risk(obj, now)
        self._paper_observe(obj, now)
        self._resolve_unknown()
        if reconnect or self.reconciled_boot != obj["boot"]:
            self.reconcile("ea_reconnect" if self.reconciled_boot is not None else "gateway_start")
        elif self._pending_filled(obj):
            self.reconcile("pending_fill")          # 掛單成交：立刻對賬（同步成交價），重錨不等 30 秒的週期
        self._step()
        return {"ok": True}

    def _pending_filled(self, obj) -> bool:
        """帳本裡的掛單在券商端已成交（對賬會跳過有指令在途的策略，那些等週期對賬）。"""
        types = {o["ticket"]: o["type"] for o in obj["orders"]}
        busy = {c["strategy"] for c in self.commands.values() if c["state"] in ("sent", "unknown")}
        return any(leg["kind"] == "pending" and types.get(leg["ticket"]) in (0, 1)
                   for sid, legs in self.legs.items() if sid not in busy for leg in legs.values())

    def _on_commands(self, obj):
        now = self.now()
        ok, why = self._account_ok(obj)
        if not ok:
            return {"ok": True, "commands": []}
        self._step()
        gates = self.send_gates()
        if gates:
            return {"ok": True, "commands": []}
        out = []
        for cmd in sorted(self.commands.values(), key=lambda c: c["issued_at"]):
            if cmd["state"] not in ("queued", "sent"):
                continue
            if now >= cmd["deadline"] - 2:
                if cmd["state"] == "queued":
                    self._emit("lost", cmd["strategy"], cmd["cid"], {"reason": "期限前未送出"})
                continue
            if cmd["state"] == "sent" and now - cmd["last_sent_at"] < self.cfg.timing.redeliver_s:
                return {"ok": True, "commands": []}         # 一次只一條在途
            payload = {k: cmd[k] for k in ("cid", "op", "sym", "type", "lots", "price", "sl", "tp", "magic",
                                           "comment", "ticket")}
            payload["not_after"] = int(cmd["deadline"] + self.skew)
            P2.validate_command(payload)
            self._emit("deliver", cmd["strategy"], cmd["cid"], {"n": cmd["deliveries"] + 1,
                                                                "not_after": payload["not_after"]})
            out.append(payload)
            break
        return {"ok": True, "commands": out}

    def _on_results(self, obj):
        acked = []
        for r in obj["results"]:
            cmd = self.commands.get(r["cid"])
            acked.append(r["cid"])
            if cmd is None:
                self.alert(f"收到不認識的指令回執 {r['cid']}")
                continue
            if cmd["state"] in ("done", "rejected", "expired"):
                continue                                         # 重發的回執：冪等
            if cmd["state"] == "lost":
                self.alert(f"已判定未執行的指令 {r['cid']} 收到回執（{r['status']}）；按回執更正並凍結", cmd["strategy"])
                if cmd["strategy"] != PROBE:
                    self.freeze(cmd["strategy"], f"指令 {r['cid']} 判定與回執矛盾")
            self._emit("result", cmd["strategy"], r["cid"], {"result": r})
            if r["status"] != "done":
                msg = ERR_TEXT.get(r["err"], r["msg"])
                self.alert(f"{cmd['action']} {cmd['leg_id']} 被拒（{r['status']}，錯誤 {r['err']}：{msg}）",
                           cmd["strategy"])
        self._step()
        return {"ok": True, "acked": acked}

    # ── 閘門 ───────────────────────────────────────────
    def _account_ok(self, obj) -> tuple[bool, str]:
        a, acc = self.cfg.account, obj["account"]
        if a.login is None:
            return False, "登記表的帳號未填（佔位），一律不送"
        if obj["source"]["server"] != a.server:
            return False, f"EA 的服務器 {obj['source']['server']} 不在白名單（{a.server}）"
        if acc["login"] != a.login:
            return False, f"EA 的帳號 {acc['login']} 不在白名單"
        if acc["trade_mode"] != "demo":
            return False, "EA 報告的不是模擬帳戶（P3 只許模擬）"
        return True, ""

    def send_gates(self) -> list[str]:
        r = []
        if not self.cfg.send_enabled:
            r.append("總開關關閉（只算不送）")
        if self.book is None or self.now() - self.book_at > self.cfg.timing.stale_book_s:
            r.append("沒有新鮮的 EA 持倉快照")
        else:
            ok, why = self._account_ok(self.book)
            if not ok:
                r.append(why)
            if not self.book["terminal"]["guard_ok"]:
                r.append("EA 自身帳戶守衛未通過")
            if not self.book["terminal"]["trade_allowed"]:
                r.append("終端不允許自動交易")
            if not self.book["terminal"]["connected"]:
                r.append("終端未連上券商")
        if not self.probe_mode and self.rules_mode != "hedging":
            r.append(self.rules_note)
        if self.reconciled_boot is None or (self.book and self.reconciled_boot != self.book["boot"]):
            r.append("尚未完成對賬")
        if r != self._gate_logged:
            self._gate_logged = r
            self.journal.append(self.now(), "gate", None, None, {"reasons": r})
        self.gate_reasons = r
        return r

    # ── 週期工作 ───────────────────────────────────────
    def tick(self):
        with self.lock:
            now = self.now()
            self._read_controls()
            for cmd in list(self.commands.values()):
                if cmd["state"] == "sent" and now > cmd["deadline"] + self.cfg.timing.unknown_grace_s:
                    self._emit("unknown", cmd["strategy"], cmd["cid"], {"deadline": iso(cmd["deadline"])})
                    self.alert(f"指令 {cmd['cid']}（{cmd['action']} {cmd['leg_id']}）超時，狀態不明；等 EA 快照確認",
                               cmd["strategy"])
                elif cmd["state"] == "queued" and now >= cmd["deadline"] - 2:
                    self._emit("lost", cmd["strategy"], cmd["cid"], {"reason": "期限前未送出"})
            if not self.probe_mode:
                self._ingest_targets()
            if self.book is not None and self.last_reconcile is not None \
                    and now - self.last_reconcile >= self.cfg.timing.reconcile_s:
                self.reconcile("periodic")
            self._step()
            self.write_status()

    def _read_controls(self):
        d = self.cfg.directory / "control"
        if not d.is_dir():
            return
        for p in sorted(d.glob("*.json")):
            try:
                req = json.loads(p.read_text(encoding="utf-8"))
                if req.get("action") == "unfreeze" and isinstance(req.get("strategy"), str):
                    self.unfreeze(req["strategy"], by="control-file")
                elif req.get("action") == "resume":
                    if self.risk.last_equity is None:
                        continue                        # 還沒有 EA 淨值：留著控制檔，下一輪再處理
                    ok, msg = self.resume(req.get("reason"), req.get("strategy"), by="control-file")
                    self.alert(("已恢復：" if ok else "恢復請求未執行：") + msg, req.get("strategy"))
            except (OSError, ValueError):
                pass
            try:
                p.unlink()
            except OSError:
                pass

    def _ingest_targets(self):
        for pipe, strat in self.cfg.strategies.items():
            path = self.cfg.targets_dir / pipe / "targets.jsonl"
            try:
                st = path.stat()
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            if self._target_mtime.get(pipe) == sig:
                continue
            self._target_mtime[pipe] = sig
            try:
                book = read_last_book(path)
            except (TargetBookError, ValueError) as exc:
                self.alert(f"{pipe} 目標檔最後一份讀不出：{exc}", strat.strategy_id)
                continue
            if book is None:
                continue
            sid = strat.strategy_id
            if book["strategy_id"] != sid:
                self.alert(f"{pipe} 的目標 strategy_id {book['strategy_id']} 與登記 {sid} 不符；不採用", sid)
                continue
            if book["seq"] <= self.last_seq.get(sid, 0):
                continue
            self._emit("target", sid, None, {"book": book})

    def target_hold(self, sid) -> str | None:
        t = self.targets.get(sid)
        if t is None:
            return "尚無目標"
        if t["status"] != "ok":
            return f"目標無效（{t['invalid_reason']}）：不動作"
        if self.now() >= pd.Timestamp(t["valid_until"]).timestamp():
            return "目標已過期（valid_until 已過）：不做任何新動作，等下一份目標"
        return None

    def _step(self):
        """推進：探測或逐策略規劃。每條策略同時最多一條在途指令。"""
        if self.probe_mode:
            if self.probe is not None:
                self.probe.step()
            return
        if self.book is None or self.reconciled_boot != self.book["boot"] \
                or self.now() - self.book_at > self.cfg.timing.stale_book_s:
            return
        gates = self.send_gates()
        for pipe, strat in self.ordered_strategies():
            sid = strat.strategy_id
            if not strat.enabled:
                continue
            if strat.paper:
                self._paper_step(strat)               # 紙上：與發送閘門無關，從不產生指令
                continue
            if any(c["strategy"] == sid and c["state"] in ACTIVE for c in self.commands.values()):
                continue
            if self.last_effect.get(sid, 0) >= self.book_at:
                continue                                 # 等反映上一個動作的新快照
            hold = self.target_hold(sid)
            if hold:
                self.notes[sid] = [hold]
                if self.targets.get(sid) is not None:
                    self._log_plan(sid, [], [hold], dry=True)
                continue
            actions, notes = self.plan_for(strat)
            actions, notes = self._risk_filter(strat, actions, notes, live=not gates)
            self.notes[sid] = notes
            if gates:
                self._log_plan(sid, actions, notes + gates, dry=True)
                continue
            self._log_plan(sid, actions, notes, dry=False)
            if actions:
                self._issue(strat, actions[0])

    def ordered_strategies(self):
        """同一輪的裁決序：登記表 priority（小者先）→ 目標 recorded_at（早者先）→ 管道名。"""
        def key(kv):
            pipe, s = kv
            return (s.priority, (self.targets.get(s.strategy_id) or {}).get("recorded_at") or "~", pipe)
        return sorted(self.cfg.strategies.items(), key=key)

    def plan_for(self, strat):
        sid = strat.strategy_id
        syminfo = {s["sym"]: s for s in self.book["symbols"]}
        legs, retired = ((self.paper.legs.get(sid, {}), self.paper.retired.get(sid, set())) if strat.paper
                         else (self.legs.get(sid, {}), self.retired.get(sid, set())))
        return plan_diff(self.targets[sid], legs, retired, syminfo,
                         self.cfg.symbol_map, strat.base_lots if strat.sizing == "fixed" else None,
                         sid in self.frozen, sizer=self._sizer(strat), now=self.now())

    def _log_plan(self, sid, actions, notes, dry, paper=False):
        seq = (self.targets.get(sid) or {}).get("seq")
        slim = [{k: v for k, v in a.items() if k != "sizing"} for a in actions]     # 手數輸入另記在風控決定裡
        h = hashlib.sha256(json.dumps([seq, slim, notes, dry] + ([True] if paper else []), sort_keys=True).encode()).hexdigest()[:16]
        if self.plan_hash.get(sid) != h:
            data = {"seq": seq, "dry": dry, "actions": slim, "notes": notes, "hash": h}
            if paper:
                data["paper"] = True
            self._emit("plan", sid, None, data)

    # ── P5 紙上對照期 ───────────────────────────────────
    def _paper_magic(self):
        return {s.strategy_id: s.magic for s in self.cfg.strategies.values()}

    def _paper_observe(self, book, now):
        """每份 EA 快照：先按當下報價檢查紙上掛單觸發與止損止盈，再讓紙上風控狀態觀察紙上帳。"""
        quotes = {s["sym"]: s for s in book["symbols"]}
        magic = self._paper_magic()
        for sid in sorted(self.paper.legs):
            for lid, leg in sorted(list(self.paper.legs[sid].items())):
                q = quotes.get(leg["sym"])
                if q is None:
                    continue
                hit = triggered(leg, float(q["bid"]), float(q["ask"]))
                if hit is None:
                    continue
                op, px = hit
                data = {"op": op, "leg_id": lid, "ticket": leg["ticket"], "sym": leg["sym"], "side": leg["side"],
                        "type": leg["otype"], "lots": leg["lots"], "price": px, "sl": leg["sl"], "tp": leg["tp"],
                        "quote": {"bid": q["bid"], "ask": q["ask"]}, "server_time": book["times"]["server"],
                        "gmt": book["times"]["gmt"], "magic": magic.get(sid, 0), "rest_ticket": 0}
                self._emit("paper_fill", sid, None, data)
        if not self.paper_cfg.strategies:
            return
        synth = self.paper.synthetic_book(book, magic)
        for kind, sid, data in self.paper.risk.observe(synth, now, self.paper_cfg, self._quotes(book)):
            self._emit("paper_risk", sid, None, {"kind": kind, "data": data})
            if kind == "breaker_trip":
                self.alert(f"紙上策略熔斷（{data.get('rule')}）：紙上帳只停新增風險", sid)

    def _paper_step(self, strat):
        """紙上策略一輪：補差 → 紙上風控 → 按當下 EA 報價成交在紙上帳；每成交一個動作立刻重算，直到收斂。"""
        sid = strat.strategy_id
        hold = self.target_hold(sid)
        if hold:
            self.notes[sid] = [hold]
            if self.targets.get(sid) is not None:
                self._log_plan(sid, [], [hold], dry=True, paper=True)
            return
        for _ in range(MAX_PAPER_ACTIONS):
            actions, notes = self.plan_for(strat)
            actions, notes = self._risk_filter(strat, actions, notes, live=True, paper=True)
            seq = self.targets[sid]["seq"]
            todo = []
            for a in actions:
                if (sid, seq, a["leg_id"], a["action"]) in self.paper.done:
                    notes.append(f"{a['leg_id']} {a['action']} 這一版目標已在紙上成交過，不重做（等下一份目標）")
                else:
                    todo.append(a)
            self.notes[sid] = notes
            self._log_plan(sid, todo, notes, dry=False, paper=True)
            if not todo:
                return
            self._paper_fill(strat, todo[0])

    def _paper_fill(self, strat, a):
        sid = strat.strategy_id
        si = next((s for s in self.book["symbols"] if s["sym"] == a["sym"]), None)
        if si is None:
            return
        bid, ask = float(si["bid"]), float(si["ask"])
        t = self.targets[sid]
        op = a["action"]
        data = {"op": op, "action": op, "seq": t["seq"], "leg_id": a["leg_id"], "sym": a["sym"], "type": a["type"],
                "lots": a["lots"], "sl": a["sl"], "tp": a["tp"], "quote": {"bid": si["bid"], "ask": si["ask"]},
                "server_time": self.book["times"]["server"], "gmt": self.book["times"]["gmt"],
                "magic": strat.magic, "base": a.get("base"), "risk_decision": a.get("risk_decision"),
                "ticket": 0, "rest_ticket": 0}
        for key in ("group", "anchor", "reanchor"):
            if a.get(key) is not None:
                data[key] = a[key]
        leg = self.paper.legs.get(sid, {}).get(a["leg_id"])
        want = next((x for x in (t.get("positions") or []) + (t.get("pending") or []) if x["leg_id"] == a["leg_id"]),
                    None)
        if want is not None and want.get("entry_price") is not None:
            data["signal_price"] = want["entry_price"]
        if op in ("open", "pending"):
            data.update(side=a["side"], ticket=self.paper.new_ticket(),
                        price=(ask if a["side"] == "long" else bid) if op == "open" else a["price"])
        elif leg is None:
            return
        elif op == "close":
            data.update(side=leg["side"], ticket=leg["ticket"], type=leg["otype"],
                        price=bid if leg["side"] == "long" else ask)
            if a.get("partial") and leg["lots"] - a["lots"] > 1e-9:
                data["rest_ticket"] = self.paper.new_ticket()
        elif op in ("modify", "reanchor"):
            data.update(side=leg["side"], ticket=leg["ticket"], type=leg["otype"], price=leg["price"],
                        order_price=a["price"])
        elif op == "delete":
            data.update(side=leg["side"], ticket=leg["ticket"], type=leg["otype"], price=leg["price"])
        self._emit("paper_fill", sid, None, data)

    # ── P4 組合風控 ─────────────────────────────────────
    def _inv_map(self):
        return {v: k for k, v in self.cfg.symbol_map.items()}

    def _quotes(self, book=None):
        book = book or self.book
        inv = self._inv_map()
        return {inv.get(s["sym"], s["sym"]): {"bid": s["bid"], "ask": s["ask"]} for s in book["symbols"]}

    def _observe_risk(self, book, now):
        for kind, sid, data in self.risk.observe(book, now, self.live_cfg, self._quotes(book),
                                                 groups=self._ticket_groups()):
            self._emit(kind, sid, None, data)
            if kind == "risk_halt":
                self.alert(f"全帳戶全停：峰值回撤 {data['drawdown_pct']}% 達上限，停止一切新增風險（減倉照常）；"
                           "需人工恢復（fx live gateway resume --reason …）")
            elif kind == "risk_daily_lock":
                self.alert(f"帳戶當日虧損 {data['loss_pct']}% 達上限：今天（UTC）不再新增風險")
            elif kind == "breaker_trip":
                rule = data.get("rule")
                if rule == "daily":
                    why = "當日已實現虧損達熔斷線（下一個 UTC 日自動解除）"
                elif rule == "drawdown":
                    why = "策略回撤達上限（需人工恢復：fx live gateway resume --strategy …）"
                else:
                    why = f"連續虧損 {data.get('losses', '?')} 筆（需人工恢復：fx live gateway resume --strategy …）"
                self.alert(f"單策略熔斷：{why}；只停新增風險，已有倉照目標管理", sid)

    def _ticket_groups(self) -> dict:
        """票號 → "策略/分批組"（分批止盈的各段）。由帳本狀態推得：已成交的開倉／掛單指令與帳本裡的 leg。"""
        out = {}
        for c in self.commands.values():
            r = c.get("result")
            if c.get("group") and r and r.get("status") == "done" and c["action"] in ("open", "pending") and r["ticket"]:
                out[r["ticket"]] = f"{c['strategy']}/{c['group']}"
        for sid, legs in self.legs.items():
            for leg in legs.values():
                if leg.get("group"):
                    out[leg["ticket"]] = f"{sid}/{leg['group']}"
        return out

    def _sizer(self, strat):
        sid = strat.strategy_id
        t = self.targets.get(sid) or {}
        rc = self.risk_cfg
        pct = rc.per_trade_risk_pct
        sz = (t.get("risk_basis") or {}).get("sizing") or {}
        if t.get("engine") == "fx_next" and sz.get("mode") == "risk" and sz.get("risk_pct"):
            pct = min(float(sz["risk_pct"]), pct)
        book = self.book
        quotes = self._quotes()

        def size(leg, brk, si, kind):
            sym = leg["symbol"]
            spec = self.cfg.symbol_specs.get(sym)
            price = (si["ask"] if leg["side"] == "long" else si["bid"]) if kind == "position" else leg["price"]
            s = {"mode": strat.sizing, "fixed_lots": strat.base_lots, "symbol": sym, "spec": spec,
                 "account_ccy": book["account"]["currency"], "quotes": quotes, "equity": book["funds"]["equity"],
                 "risk_pct": pct, "cap_pct": rc.per_trade_risk_pct, "price": price, "stop": leg["stop"],
                 "buffer_price": (rc.risk_buffer_pips.get(sym, 0.0) * float(spec["pip_size"])) if spec else 0.0,
                 "size_factor": float(leg["risk_basis"]["size_factor"]), "lot_step": si["lot_step"],
                 "lot_min": si["lot_min"], "lot_max": si["lot_max"], "max_lots": strat.max_lots}
            r = size_base(s)
            return r["lots"], r["reason"], s
        return size

    def _holding_items(self, exclude_ticket, quotes, *, unmanaged=False):
        """系統單的全部風險：EA 快照裡帶已登記策略 magic 的票據（持倉與掛單）+ 帳本已記、快照還沒反映的 leg
        + 在途的開倉／掛單指令（保留額度）。人手單、孤兒單（含 magic 0）不計入（追加裁定）；
        unmanaged=True 只返回它們（供參考）。被改的那條 leg（exclude_ticket）標 replaced：額度裡排除、浮動照算。"""
        book, inv = self.book, self._inv_map()
        owner = {s.magic: s.strategy_id for s in self.live_cfg.strategies.values()}
        fxn = {sid for sid, t in self.targets.items() if t.get("engine") == "fx_next"}
        in_book = {o["ticket"] for o in book["orders"]}
        gone = {h["ticket"] for h in book["closed"]}
        groups = self._ticket_groups()
        items = []
        for o in sorted(book["orders"], key=lambda o: o["ticket"]):
            if (o["magic"] in owner) == unmanaged:
                continue
            sym = inv.get(o["sym"], o["sym"])
            pos = o["type"] in (0, 1)
            q = quotes.get(sym)
            mark = (q["bid"] + q["ask"]) / 2 if (pos and q) else o["open_price"]
            sid = owner.get(o["magic"])
            it = {"ref": f"#{o['ticket']}", "sym": sym, "side": "long" if o["type"] in (0, 2, 4) else "short",
                  "kind": "position" if pos else "pending", "lots": o["lots"], "entry": o["open_price"],
                  "sl": o["sl"], "mark": mark, "owner": sid, "fx_next": sid in fxn}
            if unmanaged:
                it["magic"] = o["magic"]
            elif groups.get(o["ticket"]):
                it["group"] = groups[o["ticket"]]           # 分批的各段：倉位名額只算一個
            if o["ticket"] == exclude_ticket:
                it["replaced"] = True
            items.append(it)
        if unmanaged:
            return items
        for sid in sorted(self.legs):
            for lid, leg in sorted(self.legs[sid].items()):
                t = leg["ticket"]
                if t in in_book or t in gone or t == exclude_ticket:
                    continue
                items.append({"ref": f"{sid}/{lid}", "sym": inv.get(leg["sym"], leg["sym"]), "side": leg["side"],
                              "kind": "reserved", "lots": leg["lots"], "entry": leg["price"], "sl": leg["sl"],
                              "mark": leg["price"], "owner": sid, "fx_next": sid in fxn,
                              **({"group": f"{sid}/{leg['group']}"} if leg.get("group") else {})})
        for c in sorted(self.commands.values(), key=lambda c: (c["issued_at"], c["cid"])):
            if c["state"] not in ACTIVE or c["action"] not in ("open", "pending") or c["strategy"] == PROBE:
                continue
            sym = inv.get(c["sym"], c["sym"])
            q = quotes.get(sym) or {}
            px = c["price"] or (q.get("ask") if c["side"] == "long" else q.get("bid")) or 0.0
            items.append({"ref": f"cid:{c['cid']}", "sym": sym, "side": c["side"], "kind": "reserved",
                          "lots": c["lots"], "entry": px, "sl": c["sl"], "mark": px, "owner": c["strategy"],
                          "fx_next": c["strategy"] in fxn,
                          **({"group": f"{c['strategy']}/{c['group']}"} if c.get("group") else {})})
        return items

    def _paper_items(self, exclude_ticket, quotes):
        """紙上帳的全部風險（紙上策略之間互相計額度，與真帳戶無關）。"""
        inv = self._inv_map()
        fxn = {sid for sid, t in self.targets.items() if t.get("engine") == "fx_next"}
        items = []
        for sid in sorted(self.paper.legs):
            for lid, leg in sorted(self.paper.legs[sid].items()):
                sym = inv.get(leg["sym"], leg["sym"])
                pos = leg["kind"] == "position"
                q = quotes.get(sym)
                it = {"ref": f"paper#{leg['ticket']}", "sym": sym, "side": leg["side"],
                      "kind": "position" if pos else "pending", "lots": leg["lots"], "entry": leg["price"],
                      "sl": leg["sl"], "mark": (q["bid"] + q["ask"]) / 2 if (pos and q) else leg["price"],
                      "owner": sid, "fx_next": sid in fxn}
                if leg.get("group"):
                    it["group"] = f"{sid}/{leg['group']}"
                if leg["ticket"] == exclude_ticket:
                    it["replaced"] = True
                items.append(it)
        return items

    def _account_inputs(self, risk=None):
        r, book = risk or self.risk, self.book
        eq = float(book["funds"]["equity"])
        return {"currency": book["account"]["currency"], "equity": eq, "balance": book["funds"]["balance"],
                "day": r.day, "day_start_equity": r.day_start_equity if r.day_start_equity else eq,
                "drawdown_ref": r.drawdown_ref if r.drawdown_ref else eq, "halted": r.halted is not None,
                "daily_locked": r.daily_locked is not None and r.daily_locked == r.day}

    def _risk_inputs(self, strat, a, paper=False):
        sid = strat.strategy_id
        book, now = self.book, self.now()
        risk = self.paper.risk if paper else self.risk
        own_legs = self.paper.legs if paper else self.legs
        quotes = self._quotes()
        inv = self._inv_map()
        sym = inv.get(a["sym"], a["sym"])
        si = next((s for s in book["symbols"] if s["sym"] == a["sym"]), None)
        exclude, group = None, a.get("group")
        if a["action"] in ("open", "pending"):
            side, lots, stop = a["side"], a.get("group_lots", a["lots"]), a["sl"]       # 分批：整筆（未開各段合計）
            price = a["price"] if a["action"] == "pending" else (
                (si["ask"] if side == "long" else si["bid"]) if si else 0.0)
        else:
            leg = own_legs.get(sid, {}).get(a["leg_id"])
            if leg is None:
                return None
            side, lots, stop, exclude = leg["side"], leg["lots"], a["sl"], leg["ticket"]
            group = leg.get("group")
            if leg["kind"] == "pending":
                price = a["price"]
            else:
                entry = leg["price"]
                loss_side = bool(stop) and (stop < entry if side == "long" else stop > entry)
                price = entry if loss_side else ((si["bid"] if side == "long" else si["ask"]) if si else entry)
        items = self._paper_items(exclude, quotes) if paper else self._holding_items(exclude, quotes)
        syms = sorted({sym} | {it["sym"] for it in items} | set(quotes))
        t = self.targets.get(sid) or {}
        out = {
            "v": INPUT_VERSION, "at": iso(now), "cfg": self.risk_norm, "cfg_hash": self.risk_hash,
            "action": {"strategy": sid, "seq": t.get("seq"), **{k: a.get(k) for k in (
                "action", "leg_id", "risk", "sym", "lots", "price", "sl", "tp", "ticket")}},
            "intent": {"symbol": sym, "direction": side, "price": price, "stop": stop, "lots": lots,
                       **({"group": f"{sid}/{group}"} if group else {})},
            "sizing": a.get("sizing") if a["action"] in ("open", "pending") else None,
            "account": self._account_inputs(risk), "items": items, "quotes": quotes,
            "specs": {s: self.cfg.symbol_specs.get(s) for s in syms},
            "market": {"decision_ns": int(round(now * 1e9)), "recv_ns": risk.quote_recv_ns(sym),
                       "book_age_s": round(now - self.book_at, 3)},
            "strategy": {"id": sid, "engine": t.get("engine"), "breaker": risk.breaker_reason(sid),
                         "priority": strat.priority, "sizing": strat.sizing,
                         "stats": risk.strategy_inputs(strat)},
            "system": risk.system_inputs(self._sids(paper)),
        }
        if paper:
            out["paper"] = True
        return out

    def _sids(self, paper=False):
        c = self.paper_cfg if paper else self.live_cfg
        return [s.strategy_id for s in c.strategies.values()]

    def _system_now(self):
        """(系統單盈虧, 各策略浮動)：帳本已實現 + 當前快照浮動。"""
        flo, _ = floating_pnl(registered_positions(self.book, self.live_cfg), self._quotes(), self.cfg.symbol_specs,
                              self.book["account"]["currency"])
        realized = self.risk.realized(self._sids())
        return round(sum(realized.values()) + sum(flo.values()), 6), flo

    def _tries(self, sid, seq, a):
        return [c for c in self.commands.values()
                if c["strategy"] == sid and c["seq"] == seq and c["leg_id"] == a["leg_id"] and c["action"] == a["action"]]

    def _issuable(self, sid, a):
        tries = self._tries(sid, self.targets[sid]["seq"], a)
        return not any(c["state"] in ("done", "rejected") for c in tries) and len(tries) < self.cfg.timing.max_attempts

    def _risk_filter(self, strat, actions, notes, *, live, paper=False):
        """新增風險動作逐一過組合閘門；減倉類原樣放行。只判「這一輪會送的第一個」新增風險動作，
        其後的留到下一輪（屆時前一個已成在途保留額度）。paper=True：用紙上帳與紙上風控狀態判。"""
        sid = strat.strategy_id
        out = []
        seq = (self.targets.get(sid) or {}).get("seq")
        for a in actions:
            if a["risk"] not in NEW_RISK or out:
                out.append(a)
                continue
            covered = self.group_ok.get((sid, seq, f"{sid}/{a['group']}", paper)) if a.get("group") else None
            if a.get("group") and (sid, seq, f"{sid}/{a['group']}", paper) in self.group_ok:
                out.append({**a, "risk_decision": covered})     # 同組整筆已放行
                continue
            inp = self._risk_inputs(strat, a, paper=paper)
            if inp is None:
                notes.append(f"{a['leg_id']} {a['action']} 不送：帳本裡找不到這條 leg，無法評估風險")
                continue
            dec = evaluate(inp)
            eid = self._log_decision(strat, a, inp, dec, live, paper=paper)
            if dec["accepted"]:
                out.append({**a, "risk_decision": eid})
            else:
                notes.append(f"{a['leg_id']} {a['action']} 被風控擋下：{risk_text(dec['reasons'])}")
        return out, notes

    def _log_decision(self, strat, a, inp, dec, live, paper=False):
        sid = strat.strategy_id
        key_of = [sid, a["leg_id"], a["action"]]
        key = digest([inp["action"]["seq"], a["lots"], a["sl"], a["price"], dec["accepted"], dec["reasons"],
                      live])[:16]
        if paper:
            must = dec["accepted"] and (sid, inp["action"]["seq"], a["leg_id"], a["action"]) not in self.paper.done
            if not must and self.paper.risk.last_decision.get(tuple(key_of)) == key:
                return None
            return self._emit("paper_decision", sid, None, {"key_of": key_of, "key": key, "live": False,
                                                            "paper": True, "inputs": inp, "decision": dec})
        must = live and dec["accepted"] and self._issuable(sid, a)
        if not must and self.risk.last_decision.get(tuple(key_of)) == key:
            return None
        return self._emit("risk_decision", sid, None, {"key_of": key_of, "key": key, "live": live,
                                                       "inputs": inp, "decision": dec})

    def resume(self, reason, strategy=None, by="cli") -> tuple[bool, str]:
        """人工恢復：不給 strategy ⟹ 解除全帳戶全停（系統單盈虧的峰值重設為現值）；給 strategy ⟹ 解除它的
        連虧熔斷（之前的虧損不再計入）與最大回撤熔斷（峰值重設為當下權益）。日虧熔斷與當日虧損鎖不由此解除，
        下一個 UTC 日自動解除。"""
        with self.lock:
            if not isinstance(reason, str) or not reason.strip():
                return False, "恢復必須附原因"
            if strategy is None:
                if self.risk.halted is None:
                    return False, "帳戶沒有全停"
                if self.risk.last_equity is None or self.book is None:
                    return False, "尚未收到 EA 淨值"
                system, _ = self._system_now()
                self._emit("risk_resume", None, None, {"scope": "account", "reason": reason.strip(), "by": by,
                                                       "equity": self.risk.last_equity, "system": system,
                                                       "previous_peak": self.risk.sys_peak,
                                                       "halt": self.risk.halted})
                return True, f"全帳戶恢復新增風險；系統單盈虧峰值重設為現值 {system}"
            strat = self.cfg.by_strategy().get(strategy)
            if strat is None:
                return False, f"登記表裡沒有策略 {strategy}"
            if strat.paper:
                return self._paper_resume(strat, reason.strip(), by)
            # 先取快照：_emit(risk_resume) 會就地清掉 breakers 裡的同一個 dict
            have = dict(self.risk.breakers.get(strategy) or {})
            if "consecutive" not in have and "drawdown" not in have:
                return False, f"{strategy} 沒有需要人工恢復的熔斷（日虧熔斷下一個 UTC 日自動解除）"
            if self.risk.last_equity is None or self.book is None:
                return False, "尚未收到 EA 淨值"
            mine = [r for r in self.risk.trades.values() if r["strategy"] == strategy]
            _, last = consecutive_losses(mine, self.risk.streak_since.get(strategy))
            _, flo = self._system_now()
            curve = round(self.risk.realized([strategy])[strategy] + flo.get(strategy, 0.0), 6)
            self._emit("risk_resume", strategy, None, {"scope": strategy, "reason": reason.strip(), "by": by,
                                                       "since": last, "peak": curve,
                                                       "equity": self.risk.last_equity,
                                                       "cleared": sorted(k for k in have if k != "daily")})
            return True, f"{strategy} 解除熔斷（{'、'.join(sorted(k for k in have if k != 'daily'))}），峰值重設為 {curve}"

    def _paper_resume(self, strat, reason, by):
        """紙上策略的連虧／最大回撤熔斷人工恢復：只動紙上風控狀態。"""
        sid, pr = strat.strategy_id, self.paper.risk
        have = dict(pr.breakers.get(sid) or {})
        if "consecutive" not in have and "drawdown" not in have:
            return False, f"{sid}（紙上）沒有需要人工恢復的熔斷"
        if pr.last_equity is None or self.book is None:
            return False, "尚未收到 EA 淨值"
        _, last = consecutive_losses([r for r in pr.trades.values() if r["strategy"] == sid], pr.streak_since.get(sid))
        curve = round(pr.realized([sid])[sid] + pr.last_floating.get(sid, 0.0), 6)
        self._emit("paper_risk", sid, None, {"kind": "risk_resume", "data": {
            "scope": sid, "reason": reason, "by": by, "since": last, "peak": curve, "equity": pr.last_equity,
            "cleared": sorted(k for k in have if k != "daily")}})
        return True, f"{sid}（紙上）解除熔斷，峰值重設為 {curve}"

    def paper_status(self) -> dict:
        """紙上帳總覽：各紙上策略的虛擬持倉、已平倉段數、統計與最近成交。"""
        pr = self.paper.risk
        out = {"strategies": {}, "fills": self.paper.fills[:20], "closed_segments": len(self.paper.closed),
               "equity": pr.last_equity, "halted": pr.halted,
               "daily_locked": pr.daily_locked is not None and pr.daily_locked == pr.day}
        for s in self.paper_cfg.strategies.values():
            sid = s.strategy_id
            out["strategies"][sid] = {"legs": self.paper.legs.get(sid, {}),
                                      "stats": pr.strategy_stats(s), "breaker": pr.breakers.get(sid) or None,
                                      "last_refusal": pr.last_refusal.get(sid)}
        return out

    def risk_status(self) -> dict:
        r = self.risk
        out = {"config_hash": self.risk_hash, "config": self.risk_norm, "equity": r.last_equity, "day": r.day,
               "day_start_equity": r.day_start_equity, "drawdown_ref": r.drawdown_ref,
               "lifetime_peak": r.lifetime_peak, "halted": r.halted,
               "daily_locked": r.daily_locked is not None and r.daily_locked == r.day,
               "drawdown_pct": None, "day_change_pct": None, "holding": None, "quotes": {},
               "system": None, "unmanaged": None}
        if r.last_equity and r.drawdown_ref:
            out["drawdown_pct"] = round((1 - r.last_equity / r.drawdown_ref) * 100, 4)
        if r.last_equity and r.day_start_equity:
            out["day_change_pct"] = round((r.last_equity / r.day_start_equity - 1) * 100, 4)
        now = self.now()
        for sym, q in sorted(r.quotes.items()):
            out["quotes"][sym] = {"bid": q["bid"], "ask": q["ask"],
                                  "unchanged_s": None if q["changed_at"] is None else round(now - q["changed_at"], 1)}
        if self.book is not None:
            quotes = self._quotes()
            items = self._holding_items(None, quotes)
            syms = sorted({it["sym"] for it in items} | set(quotes))
            h = aggregate({"cfg": self.risk_norm, "items": items, "quotes": quotes,
                           "specs": {s: self.cfg.symbol_specs.get(s) for s in syms},
                           "account": self._account_inputs()})
            eq = float(self.book["funds"]["equity"]) or 1.0
            out["holding"] = {**h, "open_risk_pct": round(h["open_risk"] / eq * 100, 4),
                              "colleague_risk_pct": round(h["colleague_risk"] / eq * 100, 4),
                              "usd_long_x": round(h["usd_long"] / eq, 4), "usd_short_x": round(h["usd_short"] / eq, 4)}
            system, flo = self._system_now()
            realized = self.risk.realized(self._sids())
            sd, sp = r.sys_day, r.sys_peak
            out["system"] = {
                "pnl": system, "realized": round(sum(realized.values()), 6), "floating": round(sum(flo.values()), 6),
                "day_start": sd and sd["system"], "day_equity": sd and sd["equity"],
                "day_change": None if sd is None else round(system - sd["system"], 6),
                "day_change_pct": None if sd is None else round((system - sd["system"]) / sd["equity"] * 100, 4),
                "peak": sp and sp["peak"], "peak_equity": sp and sp["equity"],
                "drawdown": None if sp is None else round(sp["peak"] - system, 6),
                "drawdown_pct": None if sp is None else round((sp["peak"] - system) / sp["equity"] * 100, 4)}
            um = self._holding_items(None, quotes, unmanaged=True)
            uh = aggregate({"cfg": self.risk_norm, "items": um, "quotes": quotes,
                            "specs": {s: self.cfg.symbol_specs.get(s) for s in sorted({it["sym"] for it in um}
                                                                                       | set(quotes))},
                            "account": self._account_inputs()})
            uflo, unotes = floating_pnl([{**it, "owner": "unmanaged"} for it in um if it["kind"] == "position"],
                                        quotes, self.cfg.symbol_specs, self.book["account"]["currency"])
            out["unmanaged"] = {"note": "人手單與孤兒單：不計入任何風控額度，只供參考",
                                "tickets": [{"ticket": int(it["ref"][1:]), "magic": it["magic"], "sym": it["sym"],
                                             "side": it["side"], "kind": it["kind"], "lots": it["lots"]} for it in um],
                                "count": uh["count"], "open_risk": uh["open_risk"],
                                "open_risk_pct": round(uh["open_risk"] / eq * 100, 4),
                                "usd_long_x": round(uh["usd_long"] / eq, 4), "usd_short_x": round(uh["usd_short"] / eq, 4),
                                "floating": uflo.get("unmanaged", 0.0), "unvalued": uh["unvalued"] + unotes}
        return out

    def _issue(self, strat, a, *, seq=None, sid=None, magic=None):
        if strat is not None and getattr(strat, "paper", False):
            self.alert(f"紙上策略不得產生交給 EA 的指令（{a['action']} {a['leg_id']}）；已拒絕", strat.strategy_id)
            return None
        sid = sid or strat.strategy_id
        seq = self.targets[sid]["seq"] if seq is None else seq
        tries = self._tries(sid, seq, a)
        if any(c["state"] in ("done", "rejected") for c in tries):
            return None                       # 這一版目標已執行或已被拒：等下一份目標
        attempt = len(tries)
        if attempt >= self.cfg.timing.max_attempts:
            self.alert(f"{a['action']} {a['leg_id']} 已試 {attempt} 次仍未確認執行；停手等人工", sid)
            if sid != PROBE:
                self.freeze(sid, f"{a['leg_id']} 動作反覆未確認")
            return None
        cid = cid_for(sid, seq, a["leg_id"], a["action"], attempt)
        cmd = {"seq": seq, "leg_id": a["leg_id"], "action": a["action"], "op": a.get("op", a["action"]),
               "risk": a["risk"],
               "sym": a["sym"], "type": a["type"], "lots": a["lots"], "price": a["price"], "sl": a["sl"],
               "tp": a["tp"], "ticket": a["ticket"], "side": a.get("side"), "attempt": attempt,
               "magic": magic or strat.magic, "comment": comment_for(cid, sid, a["leg_id"]),
               "deadline": self.now() + self.cfg.timing.command_ttl_s,
               "base": a.get("base"), "risk_decision": a.get("risk_decision")}
        for key in ("group", "group_lots", "anchor", "reanchor"):     # 只在用到時才有（舊動作的記錄不變）
            if a.get(key) is not None:
                cmd[key] = a[key]
        P2.validate_command({**{k: cmd[k] for k in ("op", "sym", "type", "lots", "price", "sl", "tp", "magic",
                                                     "comment", "ticket")}, "cid": cid, "not_after": int(cmd["deadline"])})
        self._emit("command", sid, cid, cmd)
        return cid

    # ── 不明狀態的解決 ──────────────────────────────────
    def _resolve_unknown(self):
        book = self.book
        done = {d["cid"]: d for d in book["done"]}
        for cmd in list(self.commands.values()):
            if cmd["state"] != "unknown" or self.book_at <= cmd["deadline"] + self.cfg.timing.unknown_grace_s:
                continue
            c = cmd["cid"]
            hit = done.get(c)
            ticket = hit["ticket"] if hit else 0
            status = hit["status"] if hit else None
            if hit is None and cmd["action"] in ("open", "pending"):
                for o in book["orders"] + book["closed"]:
                    if c in o["comment"]:
                        ticket, status = o["ticket"], "done"
                        break
            if status is None:
                self._emit("lost", cmd["strategy"], c, {"reason": "EA 快照（期限後）沒有執行紀錄"})
                continue
            o = next((o for o in book["orders"] if o["ticket"] == ticket), None)
            rest = 0
            if cmd["action"] == "close" and status == "done":
                rest = next((x["ticket"] for x in book["orders"] if x["comment"] == f"from #{cmd['ticket']}"), 0)
            r = {"cid": c, "op": cmd["op"], "status": status, "err": hit["err"] if hit else 0,
                 "msg": "由 EA 快照補記", "ticket": ticket, "rest_ticket": rest,
                 "price": o["open_price"] if o else 0.0, "lots": o["lots"] if (o and cmd["action"] != "close") else 0.0,
                 "at": book["times"]["server"]}
            self._emit("result", cmd["strategy"], c, {"result": r, "resolved_from_book": True})

    # ── 對賬 ───────────────────────────────────────────
    def reconcile(self, why: str):
        """比對帳本的票據歸屬與 EA 快照。對不上 ⟹ 凍結該策略的新風險並告警，不自動修正。"""
        book = self.book
        now = self.now()
        orders = {o["ticket"]: o for o in book["orders"]}
        closed = {o["ticket"]: o for o in book["closed"]}
        by_magic = self.live_cfg.by_magic()
        known_magics = set(by_magic) | set(self.cfg.probe_magics)   # 紙上策略的 magic 出現在真票據上 ⟹ 按孤兒只報告
        issues, orphans = [], []
        for o in book["orders"]:
            if o["magic"] not in known_magics:
                orphans.append({"ticket": o["ticket"], "sym": o["sym"], "magic": o["magic"], "lots": o["lots"]})
        busy = {c["strategy"] for c in self.commands.values() if c["state"] in ("sent", "unknown")}
        for strat in self.live_cfg.strategies.values():
            sid = strat.strategy_id
            if sid in busy:
                continue
            legs = self.legs.get(sid, {})
            mine = {t: o for t, o in orders.items() if o["magic"] == strat.magic}
            mapped = {leg["ticket"]: lid for lid, leg in legs.items()}
            for lid, leg in list(legs.items()):
                t = leg["ticket"]
                o = mine.get(t)
                if o is None:
                    rest = next((x for x in mine.values() if x["comment"] == f"from #{t}" and x["ticket"] not in mapped),
                                None)
                    if rest is not None:
                        self._emit("leg_update", sid, None, {"leg_id": lid, "fields": {
                            "ticket": rest["ticket"], "lots": rest["lots"]}, "why": f"部分平倉換票 #{t}→#{rest['ticket']}"})
                        mapped[rest["ticket"]] = lid
                        continue
                    h = closed.get(t)
                    if h is not None:
                        retire = leg["kind"] == "position" or h["type"] in (0, 1)
                        self._emit("leg_gone", sid, None, {"leg_id": lid, "ticket": t, "retire": retire,
                                                          "why": f"券商端已平倉／刪除（{h['comment'] or '無註釋'}）",
                                                          "close_price": h["close_price"]})
                        continue
                    issues.append(f"{sid} {lid}：票據 #{t} 消失且無歷史")
                    self._emit("leg_gone", sid, None, {"leg_id": lid, "ticket": t, "retire": True,
                                                      "why": "票據消失且快照歷史裡沒有"})
                    self.freeze(sid, f"票據 #{t} 消失且無歷史")
                    continue
                fields = {}
                if leg["kind"] == "pending" and o["type"] in (0, 1):
                    fields.update({"kind": "position", "otype": o["type"], "price": o["open_price"]})
                    self.journal.append(now, "fill", sid, None, {"leg_id": lid, "ticket": t, "price": o["open_price"],
                                                                 **({"order_price": leg["price"], "anchor": leg["anchor"]}
                                                                    if leg.get("anchor") else {})})
                elif leg["kind"] == "position" and o["type"] not in (0, 1):
                    issues.append(f"{sid} {lid}：部位 #{t} 在券商端是掛單")
                pt = next((s["point"] for s in book["symbols"] if s["sym"] == o["sym"]), 1e-5)
                diff = []
                if abs(o["lots"] - leg["lots"]) > 1e-9:
                    diff.append(("lots", o["lots"]))
                if abs(o["sl"] - leg["sl"]) >= pt / 2:
                    diff.append(("sl", o["sl"]))
                if abs(o["tp"] - leg["tp"]) >= pt / 2:
                    diff.append(("tp", o["tp"]))
                if diff:
                    fields.update(dict(diff))
                    issues.append(f"{sid} {lid}：#{t} 與帳本不符 {dict(diff)}")
                    self.freeze(sid, f"#{t} 手數／止損止盈與帳本不符")
                if fields:
                    self._emit("leg_update", sid, None, {"leg_id": lid, "fields": fields, "why": "對賬同步"})
            for t, o in mine.items():
                if t in mapped:
                    continue
                cmd = next((c for c in self.commands.values() if c["strategy"] == sid and c["cid"] in o["comment"]),
                           None)
                if cmd is not None and cmd["action"] in ("open", "pending"):
                    leg = {"ticket": t, "kind": "position" if o["type"] in (0, 1) else "pending", "sym": o["sym"],
                           "side": "long" if o["type"] in (0, 2, 4) else "short", "otype": o["type"],
                           "lots": o["lots"], "price": o["open_price"], "sl": o["sl"], "tp": o["tp"], "cid": cmd["cid"],
                           "base": cmd.get("base")}
                    for key in ("group", "anchor"):
                        if cmd.get(key) is not None:
                            leg[key] = cmd[key]
                    self._emit("leg_map", sid, None, {"leg_id": cmd["leg_id"], "leg": leg, "why": "按訂單註釋認領"})
                    continue
                issues.append(f"{sid}：#{t} 帶本策略 magic 但不在帳本")
                self.freeze(sid, f"出現不在帳本的票據 #{t}")
        if orphans and [o["ticket"] for o in orphans] != [o["ticket"] for o in self.orphans]:
            self.alert(f"孤兒票據（magic 不在登記表，只報告不動）：{[o['ticket'] for o in orphans]}")
        self.orphans = orphans
        result = {"why": why, "ok": not issues, "issues": issues, "orphans": len(orphans), "boot": book["boot"]}
        if result != self.last_reconcile_result or why != "periodic":
            self.journal.append(now, "reconcile", None, None, result)
        self.last_reconcile_result = result
        self.last_reconcile = now
        self.reconciled_boot = book["boot"]
        return result

    # ── 狀態檔 ─────────────────────────────────────────
    def status(self) -> dict:
        now = self.now()
        self.send_gates()
        strategies = {}
        for pipe, s in self.cfg.strategies.items():
            sid = s.strategy_id
            t = self.targets.get(sid)
            rb = self.paper.risk if s.paper else self.risk
            strategies[sid] = {
                "pipeline": pipe, "magic": s.magic, "enabled": s.enabled, "base_lots": s.base_lots,
                "mode": s.mode, "sizing": s.sizing, "priority": s.priority, "engine": t and t.get("engine"),
                "breaker": rb.breakers.get(sid) or None, "last_refusal": rb.last_refusal.get(sid),
                "stats": rb.strategy_stats(s),
                "frozen": self.frozen.get(sid), "target_seq": t and t["seq"], "target_status": t and t["status"],
                "valid_until": t and t["valid_until"], "hold": self.target_hold(sid),
                "legs": (self.paper.legs if s.paper else self.legs).get(sid, {}),
                "retired": sorted((self.paper.retired if s.paper else self.retired).get(sid, ())),
                "active_commands": [c["cid"] for c in self.commands.values()
                                    if c["strategy"] == sid and c["state"] in ACTIVE],
                "notes": self.notes.get(sid, []),
                "converged": (not self.plan_for(s)[0]) if (self.book is not None and t is not None
                                                                          and self.target_hold(sid) is None) else None,
            }
        book = self.book
        return {
            "updated_at": iso(now), "pid": os.getpid(), "probe_mode": self.probe_mode,
            "mode": "live" if not self.gate_reasons else "dry", "send_enabled": self.cfg.send_enabled,
            "gate_reasons": self.gate_reasons,
            "account": {"server": self.cfg.account.server, "login": self.cfg.account.login},
            "broker_rules": {"mode": self.rules_mode, "note": self.rules_note},
            "ea": None if book is None else {
                "boot": book["boot"], "last_book_at": iso(self.book_at), "age_s": round(now - self.book_at, 1),
                "server": book["source"]["server"], "login": book["account"]["login"],
                "trade_mode": book["account"]["trade_mode"], "terminal": book["terminal"], "funds": book["funds"],
                "ea_version": book["ea"],
                "symbols": {s["sym"]: {"bid": s["bid"], "ask": s["ask"]} for s in book["symbols"]},
                "orders": len(book["orders"])},
            "reconcile": self.last_reconcile_result, "orphans": self.orphans, "risk": self.risk_status(),
            "paper": self.paper_status(),
            "strategies": strategies, "alerts": self.alerts,
            "probe": None if self.probe is None else self.probe.summary(),
        }

    def write_status(self, force=False):
        now = self.now()
        if not force and now - self._last_status < 0.5:
            return
        self._last_status = now
        path = self.cfg.directory / STATUS_FILE
        tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(self.status(), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, path)

    def close(self):
        self.journal.close()
