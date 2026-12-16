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
真倉策略（帶紙上策略 magic 的真票據按孤兒處理：只報告、不動、不計額度）。從真倉切到紙上時，原有實單例外：
撤舊掛單，已成交的照真倉規則維護到出場；反向切換不把既有紙倉搬到真倉。

全停與全部平倉（設計草案第十節；命令列 ``fx live gateway halt|close-all``、選單列寫同一種控制檔）：
- 人工全停（``manual_halt``）：所有策略（真倉與紙上）一切新增風險不送／不成交，減倉照常；帳本重放仍在，
  ``resume``（不帶 --strategy）解除（同時解除回撤全停；``resume --strategy`` 只解熔斷、不動人工全停）。
- 全部平倉兩步：``close_all_request``（確認碼＋60 秒期限）→ ``close_all_confirm``（碼對、未過期、未用過）。確認時
  先人工全停，各策略此刻的目標 seq 記為被取代（之後只認更新的目標），總開關開 ⟹ 每條真倉策略逐張平倉／撤單
  （只動 magic 屬於該策略的票據，帳本沒認領的也平；人手單、孤兒單永遠不動；以 ``closeall-<事件號>`` 為 seq 出 cid，
  與一般指令同一套去重與重試），紙上策略按當下報價在紙上帳平掉；完成記 ``close_all_done``。總開關關 ⟹ 只記下
  將平的票據（dry），真倉不動。減倉性質：凍結、回撤全停、熔斷、行情陳舊時照做。``resume`` 中止未完成的平倉。
- 重啟／EA 重連後就緒（P4 遺留 B）：首份快照的報價只當起點；每個系統品種見到報價跳動、連續兩份這樣的快照且已對賬
  ⟹ 記 ``risk_ready``，之前只放行減倉（``risk_wait`` 記開始等的時刻）。
- 券商端沒有止損的系統票據（P4 遺留 A）：風控按「單筆上限」與「入場到目標止損距離」兩者取大；下一份快照立刻對賬
  （不凍結）讓補差補送目標止損；超過一個對賬週期仍沒有止損 ⟹ 告警並記 ``stopless_ticket``。

E4 帳戶跟隨（``cfg.follow``，只在工作站執行器內用；Mac 的 ``fx live gateway`` 一律 False，行為不變）：
- 一本帳只屬一個帳號（工作站按 EA 快照的帳號分目錄，見 fx.edge.gateway_host）；白名單改成「這本帳的帳號」，
  模擬帳戶照閘門送單，真倉（非 demo）只有 ``cfg.real_armed(帳號)`` 為真才送，否則照算照記、不送（「真倉未開啟」）；
- 每條指令帶 ``acct``（EA 2.04 與當下帳號不符 ⟹ -8 拒絕）；-8 回執當作「確定沒執行」（cancelled，不算一次嘗試），
  換回帳號後同一動作照常重發；
- 券商規則不是 hedging（含沒有探測結果）⟹ 只停新增風險（減倉照送），不擋全部。

代碼審查 2026-12-01 的修正：
- 補差與全部平倉：這一版目標已被券商拒絕的動作跳過，不擋住後面的動作；全部平倉被拒的票按 30、60、120…（≤600）秒
  退避用新 cid（seq ``closeall-<id>-r<n>``）再試，最多 12 輪後告警等人工；快照說品種不允許交易 ⟹ 不送，記原因。
- 指令交給 EA 前重查（新增風險類）：人工全停、回撤全停、日虧鎖、熔斷、凍結、未就緒、全部平倉中、合約核對 ⟹
  排隊中的記 ``cancel``（不算一次嘗試），已送過的不再重送。
- 分批同組其餘各段：每段重查全停、日虧鎖、熔斷、行情陳舊；手數照第一段放行時記下的 ``group_split``。
- 策略層 resume 只重設真的觸發了的熔斷（risk_resume v2）。
- EA 快照帳戶身份（服務器、帳號、模擬）不符 ⟹ ``book_rejected``：不對賬、不更新風控，停送。
- 合約大小：快照的 lot_size 與 config/symbols.yaml 核對，不符或缺失（舊 EA）⟹ 真倉停新增風險（紙上照常）。
- 補不上止損（改止損被券商拒）：價格已越過目標止損 ⟹ 平倉；否則凍結告警（``stop_unplaceable``）。
- cid 帶帳本的鹽（journal.cid_salt）；控制檔不是 JSON 物件 ⟹ 移到 control/bad/；resume 等 EA 淨值最多 10 分鐘。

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
from .routing import GatewayConfig, Strategy
from .target_book import TargetBookError, decode_book

ACTIVE = ("queued", "sent", "unknown")
TERMINAL = ("done", "rejected", "expired", "lost", "cancelled")
PROBE = "__probe__"
STATUS_FILE = "status.json"
JOURNAL_FILE = "journal.sqlite"
MAX_ALERTS = 30
MAX_PAPER_ACTIONS = 20                  # 紙上一輪最多連續成交幾個動作（每個成交立刻生效，再重算補差）
ERR_ACCT_SWITCHED = -8                  # EA 2.04：指令的 acct 與當下登入的帳號不符（帳戶已切換）
REAL_NOT_ARMED = "真倉未開啟"
ERR_TEXT = {149: "券商禁止對沖（ERR_TRADE_HEDGE_PROHIBITED）", 150: "券商要求先進先出（ERR_TRADE_PROHIBITED_BY_FIFO）"}


def _acct_switched(r: dict) -> bool:
    return r.get("status") == "rejected" and r.get("err") == ERR_ACCT_SWITCHED


def cid_for(strategy: str, seq: int, leg: str, action: str, attempt: int, salt: str = "") -> str:
    """salt：帳本的 cid 鹽（journal.cid_salt）。空 ⟹ 舊公式（只供核對舊記錄；網關新發的指令一律帶鹽）。"""
    key = f"{strategy}|{seq}|{leg}|{action}|{attempt}"
    return hashlib.sha256((f"{salt}|{key}" if salt else key).encode()).hexdigest()[:16]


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


def resume_payload(have: dict, since, curve: float, equity: float, old_peak) -> tuple[dict, str]:
    """策略層人工恢復只重設真的觸發了的熔斷：連虧 ⟹ 之前的虧損不再計（since）；最大回撤 ⟹ 峰值重設為當下權益。
    只解連虧不動峰值（否則回撤上限被放寬）；只解回撤不清連虧計數。返回 (帳本 risk_resume 的資料, 給人看的說明)。"""
    cleared = sorted(k for k in have if k != "daily")
    data, done = {"v": 2, "cleared": cleared, "equity": equity}, []
    if "consecutive" in have:
        data["since"] = since
        done.append("連虧熔斷（之前的虧損不再計入）")
    if "drawdown" in have:
        data["peak"] = curve
        data["previous_peak"] = old_peak
        done.append(f"最大回撤熔斷（峰值重設為 {curve}）")
    kept = [x for x, k in (("連虧計數", "consecutive"), ("峰值", "drawdown")) if k not in have]
    return data, f"解除熔斷（{'、'.join(cleared)}）：" + "、".join(done) + (f"；{'、'.join(kept)}不動" if kept else "")


class Gateway:
    def __init__(self, cfg: GatewayConfig, *, now=time.time, probe: bool = False, completed_exits=None):
        self.cfg = cfg
        self.now = now
        self.lock = threading.RLock()
        cfg.directory.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(cfg.directory / JOURNAL_FILE)
        self.probe_mode = probe
        self.route_unavailable = False
        self._exit_routes = {}
        # 由帳本重放得到的持久狀態
        self.legs: dict[str, dict] = {}
        self.retired: dict[str, set] = {}
        self.targets: dict[str, dict] = {}
        self.last_seq: dict[str, int] = {}
        self.commands: dict[str, dict] = {}
        self.frozen: dict[str, str] = {}
        self.plan_hash: dict[tuple, str] = {}
        self._valid_ids: dict[str, set[str]] = {}     # 無效目標不能視為已離場
        self._live_tickets: dict[int, str] = {}       # 實帳曾認領的票（含部分平倉前的舊票）
        self._modes: dict[str, bool] = {}             # 上次路由是否為 paper（隨各帳號的 gateway_start 重放）
        self._draining: set[str] = set()             # 已改紙上，但還要管原來的實單
        self._carry: dict[str, set[str]] = {}        # 切換前已進場的 leg，不在另一本帳重開
        self.group_ok: dict[tuple, int | None] = {}   # (策略, seq, 分批組, 紙上?) → 已放行整筆的風控決定
        self.manual_halt: dict | None = None          # 人工全停新風險（halt／全部平倉設；resume 解除）
        self.close_all_reqs: dict[str, dict] = {}     # 確認碼 → 全部平倉請求
        self.flatten: dict[str, dict] = {}            # 策略 → 未完成的全部平倉 {id, seq, paper}
        self.superseded: dict[str, int] = {}          # 策略 → 被全部平倉取代的目標 seq（≤ 它的目標不再執行）
        self.close_all_last: dict | None = None       # 最近一次確認的全部平倉（顯示用）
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
        self.notes: dict[str, list] = {}               # 策略 → 本輪狀態提示（只供面板顯示，易失，每輪 _step 重算）
        self.probe = None
        self.ready = self._fresh_ready("gateway_start", None)   # 重啟／重連後的新增風險就緒（易失，每次重新等）
        self.identity_block: str | None = None        # 最近一份 EA 快照的帳戶身份不符的原因（易失；不符 ⟹ 不對賬、停送）
        self.contract_issues: dict[str, str] = {}     # 系統品種 → 合約大小核對未過的原因（易失，每份快照重算）
        self.contract_seen: dict[str, dict] = {}      # 系統品種 → EA 回報的 lot_size／tick_size／tick_value（顯示用）
        self._control_seen: dict[str, float] = {}     # 控制檔名 → 第一次看到的時刻（resume 等 EA 淨值的時限）
        self._control_stuck: set[tuple[str, int]] = set()   # 處理完卻刪不掉的控制檔（檔名, mtime）：不再重複處理（易失）
        self.stopless: dict[int, float] = {}          # 系統票據 → 首次見到「券商端沒有止損」的時刻（易失）
        self._stopless_alerted: set = set()
        self._flatten_gave_up: set = set()
        self.risk_cfg = cfg.risk if cfg.risk is not None else parse_risk(None)
        self.risk_norm = self.risk_cfg.normalized()
        self.risk_hash = digest(self.risk_norm)
        self.risk = RiskBook(self.risk_cfg)
        self.paper = PaperBook(self.risk_cfg)         # 紙上策略另有一本帳與風控狀態（P5）
        self._replay()
        # A signed route may have gone away while this account was offline.
        # Recover only identities carrying real exposure or an unresolved CID.
        # Never recover authority to open, or infer an exit merely from absence.
        saved = {}
        if cfg.follow and not probe:
            cfg = self.cfg = dataclasses.replace(cfg, strategies=dict(cfg.strategies))
            for pipe, row in self._exit_routes.items():
                sid = row["strategy_id"]
                if not self.legs.get(sid) and not any(
                        c["strategy"] == sid and c["state"] in ACTIVE for c in self.commands.values()):
                    continue
                current = cfg.by_strategy().get(sid)
                same = current and current.pipeline == pipe and current.magic == row["magic"]
                if same and (not row["retired_exit"] or current.retired_exit):
                    continue
                receipt = (completed_exits or {}).get(pipe)
                if receipt == {"strategy_id": sid, "magic": row["magic"]}:
                    row = {**row, "retired_exit": True}
                # The ledger indexes by SID and magic. Never let a replacement
                # authorize the earlier identity while its tickets remain.
                for p, candidate in list(cfg.strategies.items()):
                    if candidate.strategy_id == sid or candidate.magic == row["magic"]:
                        cfg.strategies.pop(p)
                cfg.strategies[pipe] = Strategy(**row, entry_hold="舊條目仍有未結票據，只准減少風險")
                saved[pipe] = row
            for pipe, s in cfg.strategies.items():
                if s.account_binding or s.entry_cap:
                    saved[pipe] = {k: getattr(s, k) for k in ("pipeline", "strategy_id", "magic", "enabled",
                                                           "base_lots", "sizing", "priority", "max_lots",
                                                           "max_drawdown_pct", "mode", "retired_exit")}
        self.rules_mode, self.rules_note = load_broker_rules(cfg)
        self._emit("gateway_start", None, None, {
            "send_enabled": cfg.send_enabled, "probe": probe, "account": {
                "server": cfg.account.server, "login": cfg.account.login},
            "rules": self.rules_mode, "strategies": {p: s.strategy_id for p, s in cfg.strategies.items()},
            "paper": sorted(s.strategy_id for s in cfg.paper_strategies().values()),
            **({"exit_routes": saved} if saved else {}),
            "risk": {"hash": self.risk_hash, "config": self.risk_norm}})

    # 真帳戶只看真倉策略（每次現取：登記可在運行中調整）
    @property
    def live_cfg(self):
        strategies = self.cfg.live_strategies()
        strategies.update({p: dataclasses.replace(s, mode="live") for p, s in self.cfg.strategies.items()
                           if s.strategy_id in self._draining})
        return dataclasses.replace(self.cfg, strategies=strategies)

    @property
    def paper_cfg(self):
        strategies = self.cfg.paper_strategies()
        strategies.update({p: dataclasses.replace(s, mode="paper") for p, s in self.cfg.live_strategies().items()
                           if self.paper.legs.get(s.strategy_id)})
        return dataclasses.replace(self.cfg, strategies=strategies)

    @staticmethod
    def _target_ids(book):
        return {leg["leg_id"] for k in ("positions", "pending") for leg in book.get(k) or ()}

    def _route_start(self, data):
        self._exit_routes = data.get("exit_routes", {})
        # 切換點取自舊帳本，不能用重啟時讀到的最新目標，否則會吞掉下一次進場。
        for sid in data.get("strategies", {}).values():
            paper = sid in data.get("paper", ())
            if self._modes.get(sid, paper) != paper:
                ids = self._valid_ids.get(sid, set())
                if paper:
                    self._draining.add(sid)
                    for cmd in self.commands.values():
                        if cmd["strategy"] == sid and cmd["state"] in ACTIVE and cmd["action"] in ("open", "pending"):
                            # 舊 CID 即使快速切回 exec 也不重送。已交付的仍等回執。
                            cmd["withdrawn"] = True
                            if cmd["state"] == "queued":
                                cmd.update(state="cancelled", lost_reason="策略已切換至紙上")
                    held = {lid for lid, leg in self.legs.get(sid, {}).items() if leg["kind"] == "position"}
                    self._carry[sid] = held | (ids & self.retired.get(sid, set()))
                else:
                    self._draining.discard(sid)
                    self._carry[sid] = ids | set(self.paper.legs.get(sid, {}))
            self._modes[sid] = paper

    def transition_status(self, sid):
        if sid not in self._draining:
            return {}
        n = len(self.legs.get(sid, {}))
        return {"live_tickets": n, "transition": f"切換中：還有 {n} 張實單" if n else "切換中：等待實單確認"}

    def owns_order(self, sid, ticket):
        # 純 exec 延用 magic 歸屬。退場時只處理帳本已認領的實單。
        return sid not in self._draining or any(leg["ticket"] == ticket for leg in self.legs.get(sid, {}).values())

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
        if k == "gateway_start" and not d.get("probe"):
            self._route_start(d)
        elif k == "drain_done":
            self._draining.discard(s)
        elif k == "target":
            self.targets[s] = d["book"]
            if d["book"]["status"] == "ok":
                self._valid_ids[s] = self._target_ids(d["book"])
                if self._carry.get(s):
                    self._carry[s].intersection_update(self._valid_ids[s])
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
        elif k == "cancel":                       # 送出前被取消（全停、熔斷、未就緒…）：確定沒送到 EA
            self.commands[c]["state"] = "cancelled"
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
            self.plan_hash[s, bool(d.get("paper"))] = d["hash"]
        elif k == "manual_halt":
            self.manual_halt = {"at": ev["at"], **d}
        elif k == "manual_resume":
            self.manual_halt = None
            for sid in d.get("aborted_close_all") or []:
                self.flatten.pop(sid, None)
        elif k == "close_all_request":
            self.close_all_reqs[d["code"]] = {**d, "id": ev.get("id"), "at": ev["at"], "confirmed": None}
        elif k == "close_all_confirm":
            req = self.close_all_reqs.get(d["code"])
            if req is not None:
                req["confirmed"] = ev.get("id")
            for sid, seq in (d.get("superseded") or {}).items():
                self.superseded[sid] = max(seq, self.superseded.get(sid, seq))
            for sid in d.get("flatten") or []:
                self.flatten[sid] = {"id": ev.get("id"), "seq": f"closeall-{ev.get('id')}",
                                     "paper": sid in d["paper"], "dry": d["dry"]}
            self.close_all_last = {"id": ev.get("id"), "at": ev["at"], "reason": d["reason"], "dry": d["dry"],
                                   "strategies": d["flatten"], "done": [], "would_close": d.get("would_close")}
        elif k == "close_all_done":
            self.flatten.pop(s, None)
            if self.close_all_last is not None and self.close_all_last["id"] == d["id"]:
                self.close_all_last["done"].append(s)
        elif k in RISK_EVENTS:
            self.risk.apply(k, s, d, ev["at"])
        elif k == "paper_fill":
            self.paper.apply(s, d, ev["at"])
        elif k == "paper_risk":
            self.paper.risk.apply(d["kind"], s, d["data"], ev["at"])
        elif k == "paper_decision":
            self.paper.risk.apply("risk_decision", s, d, ev["at"])
        if k in ("leg_map", "leg_update", "result") and self.legs.get(s):
            for lid, leg in self.legs[s].items():
                self._live_tickets[leg["ticket"]] = s
                if self._modes.get(s):
                    # 撤單前成交、或判 lost 後才收到的成交回執，仍須接手。
                    self._draining.add(s)
                    if leg["kind"] == "position":
                        self._carry.setdefault(s, set()).add(lid)
        if k in ("risk_decision", "paper_decision") and d["decision"]["accepted"] and (d.get("live") or d.get("paper")):
            grp = (d["inputs"].get("intent") or {}).get("group")
            if grp and d["inputs"]["action"].get("action") in ("open", "pending"):                              # 分批整筆已放行：同一版目標裡同組其餘各段沿用
                self.group_ok[(s, d["inputs"]["action"]["seq"], grp, k == "paper_decision")] = {
                    "id": ev.get("id"), "split": d.get("group_split")}          # split：放行時各段的手數（舊記錄沒有）

    def _apply_result(self, s, c, r, at):
        cmd = self.commands.get(c)
        if cmd is None:
            return
        cmd["state"] = r["status"]
        cmd["result"] = r
        cmd["finished_at"] = at
        if _acct_switched(r):
            # EA 換了帳號、沒有執行（2.04 的 -8）：確定沒下到任何帳戶 ⟹ 與送出前取消同等，不算一次嘗試
            cmd["state"] = "cancelled"
            cmd["lost_reason"] = "EA 已換登別的帳戶（-8）"
            return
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
            closed = r["lots"] or cmd["lots"]
            if r["rest_ticket"]:
                legs[lid]["ticket"] = r["rest_ticket"]
                legs[lid]["lots"] = round(legs[lid]["lots"] - closed, 8)
            elif legs[lid]["ticket"] == cmd["ticket"] and closed < legs[lid]["lots"] - 1e-9:
                # 部分平倉成功但 EA 找不到剩餘票（券商註釋格式不同）：不退役，手數先扣，換票交給對賬認領
                legs[lid]["lots"] = round(legs[lid]["lots"] - closed, 8)
                legs[lid]["rest_of"] = cmd["ticket"]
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
        return 200, self.handle_obj(kind, obj)

    def handle_obj(self, kind: str, obj: dict) -> dict:
        """已校驗過的請求（工作站的帳戶跟隨層先解析、按帳號分派後直接交進來）。"""
        with self.lock:
            self.skew = obj["times"]["gmt"] - self.now()
            out = getattr(self, "_on_" + kind)(obj)
            self.write_status()
            return out

    def mark_book_stale(self):
        """帳戶跟隨：MT4 換登到別的帳號 ⟹ 這本帳手上的快照立刻視為過期（不再規劃、不送；換回來時按重連處理：
        重新對賬、等就緒）。"""
        with self.lock:
            if self.book_at is not None:
                self.book_at = min(self.book_at, self.now() - self.cfg.timing.stale_book_s - 1)

    def _identity(self, obj) -> str | None:
        """EA 快照的帳戶身份（服務器、帳號、模擬帳戶）與登記表不符 ⟹ 原因；帳號未填（佔位）只核服務器與模擬。"""
        a, acc = self.cfg.account, obj["account"]
        if obj["source"]["server"] != a.server:
            return f"EA 的服務器 {obj['source']['server']} 不在白名單（{a.server}）"
        if a.login is not None and acc["login"] != a.login:
            return f"EA 的帳號 {acc['login']} 不在白名單"
        if a.require_demo and acc["trade_mode"] != "demo":
            return "EA 報告的不是模擬帳戶（只許模擬）"
        return None

    def _on_book(self, obj):
        now = self.now()
        why = self._identity(obj)
        if why is not None:
            # 換登到別的帳戶：不拿它對賬、不更新風控與紙上帳，保留之前的狀態；停送直到身份對得上
            if self.identity_block != why:
                self.journal.append(now, "book_rejected", None, None, {
                    "why": why, "server": obj["source"]["server"], "login": obj["account"]["login"],
                    "trade_mode": obj["account"]["trade_mode"], "boot": obj["boot"]})
                self.alert(f"EA 快照的帳戶身份不符（{why}）：不對賬、不更新風控，停止送單")
            self.identity_block = why
            return {"ok": True}
        if self.identity_block is not None:
            self.journal.append(now, "book_identity_ok", None, None, {"boot": obj["boot"]})
            self.identity_block = None
        self._contract_check(obj, now)
        reconnect =(self.boot != obj["boot"] or self.book_at is None
                     or now - self.book_at > self.cfg.timing.stale_book_s)
        if self.boot is not None and self.boot != obj["boot"]:
            self.journal.append(now, "ea_restart", None, None, {"old": self.boot, "new": obj["boot"]})
        if reconnect:
            why = "gateway_start" if self.book_at is None else "ea_reconnect"
            self.ready = self._fresh_ready(why, obj["boot"])
            self.journal.append(now, "risk_wait", None, None, {"why": why, "boot": obj["boot"]})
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
        elif self._stop_missing(obj):
            self.reconcile("stop_missing")          # 系統票據在券商端沒有止損：立刻對賬，補差馬上補送目標止損
        elif self._leg_ticket_gone(obj):
            self.reconcile("ticket_gone")           # 帳本票據已不在券商端（止損止盈觸發、部分平倉換票）：立刻認領，不等週期
        # 最後一筆平倉回執會先移除 leg，等下一份快照將已實現盈虧歸帳後才結束。
        for sid in sorted(self._draining):
            if not self.legs.get(sid) and self.last_effect.get(sid, 0) < now and not any(
                    c["strategy"] == sid and c["state"] in ACTIVE for c in self.commands.values()):
                self._emit("drain_done", sid, None, {})
        self._watch_stopless(obj, now)
        self._observe_ready(obj, now)
        self._step()
        return {"ok": True}

    # ── 重啟／重連後的新增風險就緒（P4 遺留 B）──────────────
    @staticmethod
    def _fresh_ready(why, boot):
        return {"why": why, "boot": boot, "last": {}, "moved": {}, "count": 0, "at": None}

    def _ready_symbols(self, book):
        mapped = set(self.cfg.symbol_map.values())
        syms = [s["sym"] for s in book["symbols"] if s["sym"] in mapped]
        return syms or [s["sym"] for s in book["symbols"]]

    def _observe_ready(self, book, now):
        """網關啟動或 EA 重連後：首份快照的報價只當起點（不當新鮮）；之後每個系統品種都見過報價跳動、且跳動在
        行情陳舊時限（risk.stale_market_s）內，這份快照才算「報價新鮮」。連續兩份新鮮 + 已對賬 ⟹ 就緒，記帳本 risk_ready。"""
        r = self.ready
        if r["boot"] != book["boot"]:
            return
        quotes = {s["sym"]: (s["bid"], s["ask"]) for s in book["symbols"]}
        for sym, q in quotes.items():
            old = r["last"].get(sym)
            if old is not None and old != q:
                r["moved"][sym] = now
            r["last"][sym] = q
        if r["at"] is not None:
            return
        limit = self.risk_cfg.stale_market_s
        fresh = all(sym in r["moved"] and now - r["moved"][sym] <= limit for sym in self._ready_symbols(book))
        r["count"] = r["count"] + 1 if fresh else 0
        if r["count"] >= 2 and self.reconciled_boot == book["boot"]:
            r["at"] = now
            self.journal.append(now, "risk_ready", None, None, {
                "why": r["why"], "boot": book["boot"], "fresh_books": r["count"],
                "reconcile": (self.last_reconcile_result or {}).get("why"),
                "symbols": {s: iso(r["moved"][s]) for s in sorted(r["moved"])}})

    def ready_note(self) -> str | None:
        r = self.ready
        if self.book is not None and r["boot"] == self.book["boot"] and r["at"] is not None:
            return None
        return (f"{'重啟' if r['why'] == 'gateway_start' else 'EA 重連'}後尚未就緒：等連續兩份報價新鮮的 EA 快照"
                f"（目前 {r['count']} 份）並完成對賬；只放行減倉")

    # ── 合約大小核對（手數與風險全按 config/symbols.yaml 的 contract_size 算）────────
    def _contract_check(self, book, now):
        """每份快照：EA 回報的 MODE_LOTSIZE 與 config/symbols.yaml 的 contract_size 逐品種核對。不符或缺失（舊版 EA
        沒有這欄）⟹ 真倉策略停一切新增風險並告警；紙上策略照常（只加說明）。減倉不受影響。"""
        issues, seen = {}, {}
        info = {s["sym"]: s for s in book["symbols"]}
        for sym, brk in sorted(self.cfg.symbol_map.items()):
            si = info.get(brk)
            if si is None:
                continue                                  # EA 不管這個品種：補差本來就略過它
            seen[sym] = {k: si.get(k) for k in ("lot_size", "tick_size", "tick_value")}
            try:
                want = float((self.cfg.symbol_specs.get(sym) or {})["contract_size"])
            except (KeyError, TypeError, ValueError):
                issues[sym] = f"config/symbols.yaml 沒有 {sym} 的合約大小"
                continue
            got = si.get("lot_size")
            if not got:
                issues[sym] = f"EA 沒有回報 {brk} 的合約大小（舊版下單 EA？要 2.01 起）"
            elif abs(float(got) - want) > 1e-6 * want:
                issues[sym] = f"{brk} 券商合約大小 {got} 與 config/symbols.yaml 的 {want:g} 不符"
        self.contract_seen = seen
        if issues != self.contract_issues:
            self.journal.append(now, "contract_check", None, None, {"issues": issues, "seen": seen})
            if issues:
                self.alert("合約大小核對未過：" + "；".join(issues.values()) + "；真倉策略停新增風險（紙上照常）")
            elif self.contract_issues:
                self.alert("合約大小核對已通過：真倉策略恢復按風控新增風險")
        self.contract_issues = issues

    def contract_block(self) -> str | None:
        if not self.contract_issues:
            return None
        return "合約大小核對未過（" + "；".join(self.contract_issues.values()) + "）"

    # ── 券商端沒有止損的系統票據（P4 遺留 A）────────────────
    def _owner_by_magic(self):
        return {s.magic: s.strategy_id for s in self.live_cfg.strategies.values()}

    def _stop_missing(self, obj) -> bool:
        """帳本裡有止損的 leg，在券商端止損是 0（市價成交後還沒補止損、補止損失敗、被人手刪掉）。"""
        sl = {o["ticket"]: o["sl"] for o in obj["orders"]}
        busy = {c["strategy"] for c in self.commands.values() if c["state"] in ("sent", "unknown")}
        return any(leg["ticket"] in sl and not sl[leg["ticket"]] and leg.get("sl")
                   for sid, legs in self.legs.items() if sid not in busy for leg in legs.values())

    def _leg_ticket_gone(self, obj) -> bool:
        """帳本裡的票據在券商端已不在（被止損止盈平掉、部分平倉後 EA 沒回報剩餘票）。有指令在途的策略等週期對賬。"""
        live = {o["ticket"] for o in obj["orders"]}
        busy = {c["strategy"] for c in self.commands.values() if c["state"] in ("sent", "unknown")}
        return any(leg["ticket"] not in live
                   for sid, legs in self.legs.items() if sid not in busy for leg in legs.values())

    def _watch_stopless(self, book, now):
        """帶已登記 magic、券商端止損為 0 的票據：超過一個對賬週期仍沒有止損 ⟹ 告警並記帳本 stopless_ticket。"""
        owner = self._owner_by_magic()
        cur = {}
        for o in book["orders"]:
            if o["magic"] in owner and self.owns_order(owner[o["magic"]], o["ticket"]) and not o["sl"]:
                cur[o["ticket"]] = self.stopless.get(o["ticket"], now)
        self.stopless = cur
        self._stopless_alerted &= set(cur)
        for t, since in sorted(cur.items()):
            if t in self._stopless_alerted or now - since < self.cfg.timing.reconcile_s:
                continue
            self._stopless_alerted.add(t)
            sid = owner[next(o["magic"] for o in book["orders"] if o["ticket"] == t)]
            self.journal.append(now, "stopless_ticket", sid, None, {"ticket": t, "since": iso(since),
                                                                   "age_s": round(now - since, 1)})
            self.alert(f"系統票據 #{t} 在券商端超過 {round(now - since)} 秒沒有止損（風控按單筆上限或目標止損距離的較大者計）", sid)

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
            block = self._delivery_block(cmd, obj["account"])
            if block and cmd["state"] == "queued":
                # 排隊期間出現全停／熔斷／日虧鎖／未就緒／全部平倉…：新增風險的指令不再交給 EA（確定沒送出）
                self._emit("cancel", cmd["strategy"], cmd["cid"], {"reason": block})
                self.alert(f"{cmd['action']} {cmd['leg_id']} 送出前取消：{block}", cmd["strategy"])
                continue
            if cmd["state"] == "sent" and now - cmd["last_sent_at"] < self.cfg.timing.redeliver_s:
                return {"ok": True, "commands": []}         # 一次只一條在途
            if block:
                return {"ok": True, "commands": []}         # 已送過一次：不再重送，等回執或期限後由快照判定
            payload = {k: cmd[k] for k in ("cid", "op", "sym", "type", "lots", "price", "sl", "tp", "magic",
                                           "comment", "ticket")}
            payload["not_after"] = int(cmd["deadline"] + self.skew)
            if self.cfg.follow and self.cfg.account.login is not None:
                payload["acct"] = int(self.cfg.account.login)       # EA 2.04：換了帳號 ⟹ -8 拒絕，不會下到別的帳戶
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
            if cmd["state"] in ("done", "rejected", "expired") or (
                    cmd["state"] == "cancelled" and cmd.get("result") is not None):
                continue                                         # 重發的回執：冪等
            if cmd["state"] == "lost":
                self.alert(f"已判定未執行的指令 {r['cid']} 收到回執（{r['status']}）；按回執更正並凍結", cmd["strategy"])
                if cmd["strategy"] != PROBE:
                    self.freeze(cmd["strategy"], f"指令 {r['cid']} 判定與回執矛盾")
            leg = dict(self.legs.get(cmd["strategy"], {}).get(cmd["leg_id"]) or {})    # 回執生效前的 leg
            self._emit("result", cmd["strategy"], r["cid"], {"result": r})
            if _acct_switched(r):
                self.alert(f"{cmd['action']} {cmd['leg_id']} 未執行：EA 已換登別的帳戶（-8）；換回這個帳號後照常重發",
                           cmd["strategy"])
                continue
            if r["status"] != "done":
                msg = ERR_TEXT.get(r["err"], r["msg"])
                self.alert(f"{cmd['action']} {cmd['leg_id']} 被拒（{r['status']}，錯誤 {r['err']}：{msg}）",
                           cmd["strategy"])
                self._stop_escalate(cmd, r, leg)
        self._step()
        return {"ok": True, "acked": acked}

    def _entry_hold(self, strategy, account=None):
        if self.route_unavailable:
            return "無法核對生效中的策略包，不新增風險"
        if strategy.entry_hold:
            return strategy.entry_hold
        account = account or (self.book or {}).get("account", {})
        return strategy.binding_block(self.cfg.account.server, self.cfg.account.login,
                                      real=self.cfg.follow and account.get("trade_mode") != "demo")

    def _entry_check(self, strategy, order, seq, account=None):
        """Recheck the live route and full entry at enqueue and at every delivery.

        A queued command has an immutable identity. If a new limit makes it
        oversized, cancel it before sending instead of changing the same CID.
        """
        if order.get("risk") not in NEW_RISK and order["action"] not in ("open", "pending"):
            return None
        if strategy is None or order.get("magic", strategy.magic) != strategy.magic:
            return "策略或下單編號已不在目前的路由中"
        hold = self._entry_hold(strategy, account)
        if hold or strategy.entry_cap is None:
            return hold
        sid = strategy.strategy_id
        leg = None
        if order["action"] == "modify":  # widened stop or pending repricing
            leg = self.legs.get(sid, {}).get(order["leg_id"])
            if not leg or leg["ticket"] != order["ticket"]:
                return "找不到原票，無法核對新增風險"
        from .risk_gate import entry_ceiling
        book = self.book or {}
        si = next((row for row in book.get("symbols", ()) if row["sym"] == order["sym"]), None)
        if not si:
            return "無法核對券商手數與報價"
        symbol = self._inv_map().get(order["sym"], order["sym"])
        spec = self.cfg.symbol_specs.get(symbol)
        if not spec:
            return "無法核對品種規格"
        if leg:
            price = order["price"] or leg["price"]
        else:
            price = order["price"] if order["action"] == "pending" else (
                si["ask"] if order.get("side") == "long" else si["bid"])
        ceiling = entry_ceiling({
            "symbol": symbol, "spec": spec, "account_ccy": book["account"]["currency"],
            "equity": book["funds"]["equity"], "quotes": self._quotes(), "stop": order["sl"], "price": price,
            "buffer_price": self.risk_cfg.risk_buffer_pips.get(symbol, 0.) * float(spec["pip_size"]),
            "lot_min": si["lot_min"], "lot_max": si["lot_max"], "lot_step": si["lot_step"],
            "max_lots": strategy.max_lots,
        }, {"max_lots": strategy.entry_cap[0], "max_risk_pct": strategy.entry_cap[1]})
        if ceiling["reason"]:
            return ceiling["reason"]
        lots = float((leg or order)["lots"])
        if leg:
            ticket = next((o for o in book["orders"] if o["ticket"] == leg["ticket"]), None)
            if not ticket or ticket["magic"] != strategy.magic:
                return "無法核對原票手數"
            lots = max(lots, ticket["lots"])
        total = lots
        group = (leg or order).get("group")
        if group:
            prior = self.group_ok.get((sid, seq, f"{sid}/{group}", False)) or {}
            split = (prior.get("split") if isinstance(prior, dict) else None) or order.get("group_split", {})
            remaining = dict(split)
            remaining[order["leg_id"]] = lots
            buffer = self.risk_cfg.risk_buffer_pips.get(symbol, 0.) * float(spec["pip_size"])
            distance = abs(price - order["sl"]) + buffer
            held = weighted = 0.
            # First decision holds the whole split. New sequences can contain
            # only the unopened part. Count each leg once, at current exposure.
            orders = {o["ticket"]: o for o in book["orders"]}
            for lid, other in self.legs.get(sid, {}).items():
                if other.get("group") != group or other is leg:
                    continue
                o = orders.get(other["ticket"])
                if not o or not o["sl"] or o["sym"] != order["sym"] or o["magic"] != strategy.magic:
                    return "同組已有票據未能核對止損"
                size = max(o["lots"], other["lots"], remaining.pop(lid, 0.))
                held += size
                weighted += size * (abs(o["open_price"] - o["sl"]) + buffer)
            total = max(held + sum(remaining.values()), order.get("group_lots") or 0.)
            weighted += (total - held) * distance
            if weighted * ceiling["per_lot"] / distance > book["funds"]["equity"] * strategy.entry_cap[1] / 100 + 1e-9:
                return "已成交與待開各段合計超過策略淨值風險上限"
        if (total > ceiling["lots"] + 1e-9 or lots < si["lot_min"] - 1e-9
                or abs(lots - round(lots / si["lot_step"]) * si["lot_step"]) > 1e-9):
            return "整筆入場超過策略手數、淨值風險上限或不符券商步長"
        return None

    def _delivery_block(self, cmd, account=None) -> str | None:
        """交給 EA 前重查（只對新增風險的指令；減倉、收緊、重錨永遠放行）：人工全停、回撤全停、當日虧損鎖、
        策略熔斷、凍結、重啟／重連後未就緒、全部平倉進行中、合約大小核對未過。"""
        if cmd.get("withdrawn") or self._modes.get(cmd["strategy"]):
            leg = self.legs.get(cmd["strategy"], {}).get(cmd["leg_id"])
            if cmd["action"] in ("open", "pending") or (
                    cmd["action"] == "modify" and leg and leg["kind"] == "pending"):
                return "策略已切換至紙上，禁止新增實單或移動實掛單"
        if cmd["strategy"] == PROBE or (
                cmd.get("risk") not in NEW_RISK and cmd["action"] not in ("open", "pending")):
            return None
        sid = cmd["strategy"]
        if reason := self._entry_check(self.cfg.by_strategy().get(sid), cmd, cmd["seq"], account):
            return reason
        if self.manual_halt is not None:
            return f"人工全停新風險中（{self.manual_halt.get('reason')}）"
        if self.risk.halted is not None:
            return "帳戶回撤全停"
        if self.risk.daily_locked is not None and self.risk.daily_locked == self.risk.day:
            return "當日虧損鎖"
        br = self.risk.breaker_reason(sid)
        if br:
            return risk_text([br])
        if sid in self.frozen:
            return f"策略凍結（{self.frozen[sid]}）"
        if self.flatten:
            return "全部平倉進行中"
        return self.ready_note() or self.contract_block() or self.rules_block()

    def _stop_escalate(self, cmd, r, leg):
        """補不上止損（券商拒絕改止損，例如價格已越過止損 130、凍結區間 145）：不讓持倉長時間沒有目標止損。
        價格已越過目標止損 ⟹ 直接平倉（只減倉）；否則凍結該策略並告警。都記帳本 stop_unplaceable。"""
        sid = cmd["strategy"]
        if sid == PROBE or cmd["action"] not in ("modify", "reanchor") or r["status"] != "rejected" or r["err"] <= 0:
            return
        if not leg or leg.get("kind") != "position" or leg.get("ticket") != cmd["ticket"] or not cmd["sl"] \
                or abs(float(cmd["sl"]) - float(leg.get("sl") or 0.0)) < 1e-12:
            return                                         # 不是補／改止損（例如只改止盈），或 leg 已換票
        si = next((x for x in (self.book or {}).get("symbols") or [] if x["sym"] == leg["sym"]), None)
        long = leg["side"] == "long"
        beyond = si is not None and (si["bid"] <= cmd["sl"] if long else si["ask"] >= cmd["sl"])
        strat = self.live_cfg.by_strategy().get(sid)
        data = {"leg_id": cmd["leg_id"], "ticket": cmd["ticket"], "target_sl": cmd["sl"], "broker_sl": leg.get("sl"),
                "err": r["err"], "cid": cmd["cid"], "bid": si and si["bid"], "ask": si and si["ask"],
                "beyond": bool(beyond)}
        if beyond and strat is not None and not strat.paper and not self.send_gates():
            data["escalation"] = "close"
            self.journal.append(self.now(), "stop_unplaceable", sid, None, data)
            self.alert(f"{cmd['leg_id']} 補不上止損 {cmd['sl']}（錯誤 {r['err']}），價格已越過目標止損：平倉 #{cmd['ticket']}", sid)
            self._issue(strat, {"action": "close", "leg_id": cmd["leg_id"], "risk": "reduce", "sym": leg["sym"],
                                "type": -1, "lots": leg["lots"], "price": 0.0, "sl": 0.0, "tp": 0.0,
                                "ticket": cmd["ticket"], "partial": False}, seq=f"stopfail-{cmd['cid']}")
            return
        data["escalation"] = "freeze"
        self.journal.append(self.now(), "stop_unplaceable", sid, None, data)
        self.freeze(sid, f"{cmd['leg_id']} 補不上止損 {cmd['sl']}（錯誤 {r['err']}）")
        self.alert(f"{cmd['leg_id']} 補不上止損 {cmd['sl']}（錯誤 {r['err']}）：已凍結策略新風險，請人工處理 #{cmd['ticket']}", sid)

    # ── 閘門 ───────────────────────────────────────────
    def _account_ok(self, obj) -> tuple[bool, str]:
        a, acc = self.cfg.account, obj["account"]
        if self.cfg.follow:
            if obj["source"]["server"] != a.server or acc["login"] != a.login:
                return False, f"EA 當下登入的帳戶（{obj['source']['server']} {acc['login']}）不是這本帳的帳戶"
            if acc["trade_mode"] != "demo" and not (self.cfg.real_armed is not None
                                                    and self.cfg.real_armed(acc["login"])):
                return False, f"{REAL_NOT_ARMED}（帳號 {acc['login']} 是真倉，總台還沒有簽發開啟）"
            return True, ""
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
        if not self.probe_mode and not self.cfg.follow and self.rules_mode != "hedging":
            r.append(self.rules_note)                 # 帳戶跟隨模式改由 rules_block 只停新增風險
        if self.identity_block is not None:
            r.append(f"最近一份 EA 快照帳戶身份不符：{self.identity_block}")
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

    CONTROL_ORDER = {"close_all_request": 0, "close_all_confirm": 1}

    def _read_controls(self):
        d = self.cfg.directory / "control"
        if not d.is_dir():
            return
        files = []
        for p in d.glob("*.json"):
            try:
                mt = p.stat().st_mtime_ns
                if (p.name, mt) in self._control_stuck:
                    continue                            # 已處理過、只是刪不掉：不重複執行與告警
                req = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self._quarantine(p, f"讀不出或不是有效 JSON（{type(exc).__name__}）")
                continue
            if not isinstance(req, dict):
                self._quarantine(p, f"內容不是 JSON 物件（{type(req).__name__}）")
                continue
            files.append((mt, self.CONTROL_ORDER.get(req.get("action"), 0), p.name, p, req))
        for mt, _, _, p, req in sorted(files, key=lambda x: x[:3]):    # 寫入先後（同刻：請求先於確認）
            try:
                act = req.get("action")
                by = req.get("by") or "control-file"
                if act == "unfreeze" and isinstance(req.get("strategy"), str):
                    self.unfreeze(req["strategy"], by=by)
                elif act == "resume":
                    if self.risk.last_equity is None and (req.get("strategy") or self.manual_halt is None):
                        first = self._control_seen.setdefault(p.name, self.now())
                        if self.now() - first < self.RESUME_WAIT_S:
                            continue                    # 還沒有 EA 淨值：留著控制檔，下一輪再處理
                        self.alert(f"恢復請求過期：{round(self.RESUME_WAIT_S / 60)} 分鐘內沒收到 EA 淨值，未執行"
                                   "（要恢復請重新下 resume）", req.get("strategy"))
                    else:
                        ok, msg = self.resume(req.get("reason"), req.get("strategy"), by=by)
                        self.alert(("已恢復：" if ok else "恢復請求未執行：") + msg, req.get("strategy"))
                elif act == "halt":
                    ok, msg = self.halt(req.get("reason"), by=by)
                    self.alert(("已全停新風險：" if ok else "全停請求未執行：") + msg)
                elif act == "close_all_request":
                    ok, msg = self.close_all_request(req.get("code"), req.get("expires_at"), req.get("reason"), by=by)
                    if not ok:
                        self.alert("全部平倉請求未受理：" + msg)
                elif act == "close_all_confirm":
                    ok, msg = self.close_all_confirm(req.get("code"), by=by)
                    self.alert(("全部平倉：" if ok else "全部平倉確認未執行：") + msg + f"（確認碼 {str(req.get('code'))[:16]}）")
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                self.alert(f"控制檔 {p.name} 處理失敗（{type(exc).__name__}）：已刪除")
            self._control_seen.pop(p.name, None)
            try:
                p.unlink()
            except OSError as exc:
                self._control_stuck.add((p.name, mt))
                self.alert(f"控制檔 {p.name} 已處理但刪不掉（{type(exc).__name__}）：之後不再重複處理，請手動刪除")

    RESUME_WAIT_S = 600.0               # resume 控制檔等 EA 淨值最多這麼久（之後作廢，免得很久以後才突然生效）

    def _quarantine(self, p, why):
        """壞控制檔：搬進 control/bad/（不重複處理、不讓週期工作每秒報錯），告警一次。"""
        bad = p.parent / "bad"
        try:
            bad.mkdir(exist_ok=True)
            os.replace(p, bad / f"{p.name}.{int(self.now())}")
        except OSError:
            try:
                p.unlink()
            except OSError:
                pass
        self.alert(f"控制檔 {p.name} {why}：已移到 control/bad/，未處理")

    # ── 全停新風險（人工）與全部平倉（設計草案第十節）──────────
    def halt(self, reason, by="cli", source="halt") -> tuple[bool, str]:
        """人工全停：所有策略（真倉與紙上）停止一切新增風險；減倉（全平、部分平、撤單、收緊止損、重錨）照常。
        記帳本 manual_halt，重啟重放仍在，直到 ``resume``（不帶 --strategy）。"""
        with self.lock:
            if not isinstance(reason, str) or not reason.strip():
                return False, "全停必須附原因"
            if self.manual_halt is not None:
                return True, f"已在全停中（{self.manual_halt.get('reason')}）"
            self._emit("manual_halt", None, None, {"reason": reason.strip(), "by": by, "source": source})
            self.alert(f"人工全停新風險：{reason.strip()}（減倉照常；恢復：fx live gateway resume --reason …）")
            return True, reason.strip()

    def close_all_request(self, code, expires_at, reason, by="cli") -> tuple[bool, str]:
        """全部平倉第一步：記下請求（確認碼與期限由命令列產生）。不做任何動作。"""
        with self.lock:
            if not (isinstance(code, str) and code.isalnum() and 4 <= len(code) <= 16):
                return False, "確認碼格式不對"
            if not isinstance(reason, str) or not reason.strip():
                return False, "全部平倉必須附原因"
            try:
                exp = float(expires_at)
            except (TypeError, ValueError):
                return False, "缺確認期限"
            if code in self.close_all_reqs:
                return True, "同一確認碼已記下"
            self._emit("close_all_request", None, None, {"code": code, "expires_at": exp, "expires_utc": iso(exp),
                                                         "reason": reason.strip(), "by": by})
            return True, f"已記下全部平倉請求，{iso(exp)} 前確認"

    def close_all_preview(self) -> dict:
        """此刻全部平倉會動的系統票據（只看已登記真倉策略的 magic）與紙上 leg。人手單、孤兒單不在內。"""
        owner = self._owner_by_magic()
        live = {}
        for o in (self.book or {}).get("orders") or []:
            if o["magic"] in owner and self.owns_order(owner[o["magic"]], o["ticket"]):
                live.setdefault(owner[o["magic"]], []).append(o["ticket"])
        paper = {sid: sorted(leg["ticket"] for leg in legs.values()) for sid, legs in self.paper.legs.items() if legs}
        return {"live": {k: sorted(v) for k, v in sorted(live.items())}, "paper": dict(sorted(paper.items()))}

    def close_all_confirm(self, code, by="cli") -> tuple[bool, str]:
        """全部平倉第二步：確認碼對、未過期、未用過 ⟹ 全停新風險；每條已登記策略（真倉與紙上）此刻的目標 seq 記為
        被取代（之後只認更新的目標，且全停到 resume 為止）；總開關開 ⟹ 真倉策略逐張平倉／撤單（只動帶已登記 magic
        的票據），紙上策略按當下報價在紙上帳平掉。總開關關 ⟹ 只記下將要平的票據（dry），不送。"""
        with self.lock:
            req = self.close_all_reqs.get(code) if isinstance(code, str) else None
            if req is None:
                self.journal.append(self.now(), "close_all_rejected", None, None, {"code": str(code)[:16],
                                                                                   "why": "沒有這個確認碼"})
                return False, "沒有這個確認碼（先發起 fx live gateway close-all --reason …）"
            if req["confirmed"] is not None:
                return True, f"確認碼 {code} 已確認過（請求 #{req['confirmed']}），不重做"
            if self.now() > req["expires_at"]:
                self.journal.append(self.now(), "close_all_rejected", None, None, {"code": code, "why": "已過期"})
                return False, f"確認碼 {code} 已過期（{req['expires_utc']}）；重新發起"
            if self.manual_halt is None:
                self.halt(f"全部平倉：{req['reason']}", by=by, source="close_all")
            dry = not self.cfg.send_enabled
            preview = self.close_all_preview()
            strategies = [s.strategy_id for s in self.cfg.strategies.values()]
            paper = sorted(s.strategy_id for s in self.paper_cfg.strategies.values())
            flatten = sorted(sid for sid in strategies if sid in paper or not dry)
            superseded = {sid: self.targets[sid]["seq"] for sid in sorted(strategies) if sid in self.targets}
            self._emit("close_all_confirm", None, None, {
                "code": code, "request": req["id"], "reason": req["reason"], "by": by, "dry": dry,
                "flatten": flatten, "paper": paper, "superseded": superseded, "would_close": preview})
            n = sum(len(v) for v in preview["live"].values())
            m = sum(len(v) for v in preview["paper"].values())
            if dry:
                return True, (f"總開關關閉（只算不送）：只記下將平的系統票據 {n} 張（未送出）；紙上 leg {m} 條照樣在紙上平掉；"
                              "已全停新風險")
            return True, f"開始平倉系統票據 {n} 張、紙上 leg {m} 條（人手單／孤兒單不動）；已全停新風險，恢復要 resume"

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
        if t["seq"] <= self.superseded.get(sid, 0):
            return f"目標 seq {t['seq']} 已被全部平倉取代：不再執行，等策略的下一份目標"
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
            live = dataclasses.replace(strat, mode="live") if sid in self._draining else (None if strat.paper else strat)
            paper = strat.paper or bool(self.paper.legs.get(sid))
            if sid in self.flatten:                   # 兩本帳都清完才算完成
                if self.flatten[sid]["dry"]:
                    live = None
                if paper or live is None:
                    self._paper_flatten(strat, finish=live is None)
                if live is not None:
                    self._flatten_step(live, gates)
                continue
            if not strat.enabled:
                continue
            if paper:
                self._paper_step(strat if strat.paper else dataclasses.replace(strat, mode="paper"))
            if live is None:
                continue
            strat = live
            if any(c["strategy"] == sid and c["state"] in ACTIVE for c in self.commands.values()):
                continue
            if self.last_effect.get(sid, 0) >= self.book_at:
                continue                                 # 等反映上一個動作的新快照
            entry_hold = self._entry_hold(strat)
            if (sid in self._draining or entry_hold or strat.entry_cap) and not gates:
                if self._withdraw_owned(strat, entry_hold):
                    continue
            if strat.retired_exit:
                continue  # No new target follows the final retirement receipt.
            hold = self.target_hold(sid)
            if hold:
                self.notes[sid] = [hold]
                if self.targets.get(sid) is not None:
                    self._log_plan(sid, [], [hold], dry=True)
                continue
            actions, notes = self.plan_for(strat)
            actions = self._drop_spent(sid, self.targets[sid]["seq"], actions, notes)
            actions, notes = self._risk_filter(strat, actions, notes, live=not gates)
            self.notes[sid] = notes
            if gates:
                self._log_plan(sid, actions, notes + gates, dry=True)
                continue
            self._log_plan(sid, actions, notes, dry=False)
            if actions:
                self._issue(strat, actions[0])

    def _withdraw_owned(self, strat, entry_hold):
        """自動撤掛單或完成退役只動本帳本認領的票，沿用原退避。"""
        sid = strat.strategy_id
        for a in self._flatten_actions(strat):
            leg = self.legs.get(sid, {}).get(a["leg_id"])
            if not leg or leg["ticket"] != a["ticket"]:
                continue
            reason = entry_hold
            if not strat.retired_exit:
                if a["action"] != "delete":
                    continue
                if sid not in self._draining and not reason:
                    o = next(o for o in self.book["orders"] if o["ticket"] == a["ticket"])
                    reason = self._entry_check(strat, {**a, "action": "modify", "risk": "new_risk",
                                               "price": o["open_price"], "sl": o["sl"]}, None)
                    if not reason:
                        continue
            prefix = "retired" if strat.retired_exit else "paper"
            seq, retry_at, gave_up = self._flatten_round(sid, {"seq": f"{prefix}-{a['ticket']}"}, a)
            if gave_up:
                self.alert(f"{reason or '切換至紙上'}：處理票據 #{a['ticket']} {gave_up}，請人工處理", sid)
            elif retry_at is None and self._issue(strat, a, seq=seq):
                return True
        return False

    def _flatten_actions(self, strat):
        """全部平倉此刻要做的動作：帶本策略 magic、在券商端的每一張票據（帳本認領的與未認領的都算），
        掛單先撤、持倉後平。人手單、孤兒單（magic 不是本策略）永遠不在內。"""
        mapped = {leg["ticket"]: lid for lid, leg in self.legs.get(strat.strategy_id, {}).items()}
        mine = sorted((o for o in self.book["orders"] if o["magic"] == strat.magic
                       and self.owns_order(strat.strategy_id, o["ticket"])),
                      key=lambda o: (o["type"] in (0, 1), o["ticket"]))
        out = []
        for o in mine:
            lid = mapped.get(o["ticket"], f"closeall#{o['ticket']}")
            pos = o["type"] in (0, 1)
            out.append({"action": "close" if pos else "delete", "leg_id": lid, "risk": "reduce", "sym": o["sym"],
                        "type": -1, "lots": o["lots"] if pos else 0.0, "price": 0.0, "sl": 0.0, "tp": 0.0,
                        "ticket": o["ticket"], **({"partial": False} if pos else {})})
        return out

    def _drop_spent(self, sid, seq, actions, notes):
        """補差的候選動作裡去掉：這一版目標已被券商拒絕或已執行過的（不重送，也不擋住排在後面的動作）、
        品種此刻不允許交易的（快照 trade_allowed=false：休市或停牌，送了必被拒）。在組合閘門之前做，
        所以真正送出的那一個新增風險動作一定經過評估。"""
        tradeable = {s["sym"]: s["trade_allowed"] for s in self.book["symbols"]}
        out = []
        for a in actions:
            tries = self._tries(sid, seq, a)
            if any(c["state"] == "rejected" for c in tries):
                notes.append(f"{a['leg_id']} {a['action']} 這一版目標已被券商拒絕：跳過，先做後面的動作，等下一份目標")
                continue
            if any(c["state"] == "done" for c in tries):
                continue                                 # 已執行：等反映它的快照
            if tradeable.get(a["sym"]) is False:
                notes.append(f"{a['leg_id']} {a['action']} 不送：{a['sym']} 此刻不允許交易（休市或停牌），等恢復")
                continue
            out.append(a)
        return out

    CLOSE_ALL_BACKOFF_S = 30.0          # 全部平倉的某張票被券商拒絕：隔 30、60、120… 秒（最多 600 秒）用新 cid 再試
    CLOSE_ALL_BACKOFF_MAX_S = 600.0
    CLOSE_ALL_MAX_ROUNDS = 12           # 同一張票被拒這麼多輪仍平不掉 ⟹ 不再自動試，告警等人工

    def _flatten_round(self, sid, fl, a):
        """(這一輪用的 seq, 下次可試的時刻 | None（現在就可試）, 放棄的原因 | None)。被拒過 n 次 ⟹ seq 用 closeall-<id>-r<n>（新 cid）。"""
        base = fl["seq"]
        tries = [c for c in self.commands.values() if c["strategy"] == sid and c["leg_id"] == a["leg_id"]
                 and c["action"] == a["action"] and (c["seq"] == base or str(c["seq"]).startswith(f"{base}-r"))]
        rejected = [c for c in tries if c["state"] == "rejected"]
        n = len(rejected)
        if n >= self.CLOSE_ALL_MAX_ROUNDS:
            return None, None, f"已被券商拒絕 {n} 次"
        seq = base if n == 0 else f"{base}-r{n}"
        if n:
            last = max(c.get("finished_at") or c["issued_at"] for c in rejected)
            wait = min(self.CLOSE_ALL_BACKOFF_S * 2 ** (n - 1), self.CLOSE_ALL_BACKOFF_MAX_S)
            if self.now() < last + wait:
                return seq, last + wait, None
        return seq, None, None

    def _flatten_step(self, strat, gates):
        sid, fl = strat.strategy_id, self.flatten[strat.strategy_id]
        if any(c["strategy"] == sid and c["state"] in ACTIVE for c in self.commands.values()):
            return
        if self.last_effect.get(sid, 0) >= self.book_at:
            return                                       # 等反映上一個動作的新快照
        actions = self._flatten_actions(strat)
        if not actions:
            if not self.legs.get(sid) and not self.paper.legs.get(sid):
                self._emit("close_all_done", sid, None, {"id": fl["id"]})
                self.notes[sid] = [f"全部平倉（#{fl['id']}）已完成：本策略在券商端已沒有票據"]
            return
        notes = [f"全部平倉（#{fl['id']}）：還有 {len(actions)} 張本策略票據"]
        if gates:
            self.notes[sid] = notes + gates
            self._log_plan(sid, actions, notes + gates, dry=True, close_all=fl["id"])
            return
        tradeable = {s["sym"]: s["trade_allowed"] for s in self.book["symbols"]}
        pick = None
        for a in actions:                                # 一張被拒（休市、凍結距離…）不擋住其餘的票
            name = f"{a['action']} #{a['ticket']}"
            if tradeable.get(a["sym"]) is False:
                notes.append(f"{name}：{a['sym']} 此刻不允許交易（休市或停牌），恢復後再平")
                continue
            seq, retry_at, gave_up = self._flatten_round(sid, fl, a)
            if gave_up:
                notes.append(f"{name} {gave_up}，不再自動重試；請人工處理")
                key = (fl["id"], a["ticket"])
                if key not in self._flatten_gave_up:
                    self._flatten_gave_up.add(key)
                    self.alert(f"全部平倉（#{fl['id']}）：{name} {gave_up}，不再自動重試；請人工處理", sid)
                continue
            if retry_at is not None:
                notes.append(f"{name} 已被券商拒絕，{iso(retry_at)} 後用新指令再試")
                continue
            if pick is None:
                pick = (a, seq)
        self.notes[sid] = notes
        self._log_plan(sid, actions, notes, dry=False, close_all=fl["id"])
        if pick is not None:
            self._issue(strat, pick[0], seq=pick[1])

    def _paper_flatten(self, strat, *, finish=True):
        """紙上策略的全部平倉：按當下 EA 報價在紙上帳平掉每條 leg、撤掉每張紙上掛單（從不產生指令）。"""
        sid, fl = strat.strategy_id, self.flatten[strat.strategy_id]
        quotes = {s["sym"]: s for s in self.book["symbols"]}
        left = 0
        for lid, leg in sorted(list(self.paper.legs.get(sid, {}).items())):
            q = quotes.get(leg["sym"])
            if q is None:
                left += 1
                continue
            pos = leg["kind"] == "position"
            op = "close" if pos else "delete"
            px = (float(q["bid"]) if leg["side"] == "long" else float(q["ask"])) if pos else leg["price"]
            self._emit("paper_fill", sid, None, {
                "op": op, "action": op, "seq": fl["seq"], "leg_id": lid, "sym": leg["sym"], "side": leg["side"],
                "type": leg["otype"], "lots": leg["lots"], "price": px, "sl": 0.0, "tp": 0.0,
                "quote": {"bid": q["bid"], "ask": q["ask"]}, "server_time": self.book["times"]["server"],
                "gmt": self.book["times"]["gmt"], "magic": strat.magic, "base": leg.get("base"),
                "ticket": leg["ticket"], "rest_ticket": 0, "close_all": fl["id"]})
        if left:
            self.notes[sid] = [f"全部平倉（#{fl['id']}）：紙上還有 {left} 條 leg 沒有報價，等下一份快照"]
            return
        if not finish:
            return
        self._emit("close_all_done", sid, None, {"id": fl["id"], "paper": True})
        self.notes[sid] = [f"全部平倉（#{fl['id']}）已在紙上完成"]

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
        target = self.targets[sid]
        prior = self._modes.get(sid, strat.paper) != strat.paper
        if prior and not strat.paper:  # 實掛單由 _cancel_pending 單獨撤回，不再按目標移價或重掛
            legs = {lid: leg for lid, leg in legs.items() if leg["kind"] == "position"}
        if prior or sid in self._draining or self._carry.get(sid):
            # 舊帳只維護既有 leg。新帳不得複製舊倉或其加倉；舊目標消失後可重用編號。
            blocked = set(self._carry.get(sid, ()))
            if strat.paper and sid in self._draining:
                blocked.update(self.legs.get(sid, {}))
                blocked.update(c["leg_id"] for c in self.commands.values() if c["strategy"] == sid
                               and c["state"] in ("sent", "unknown") and c["action"] in ("open", "pending"))

            def keep(leg):
                lid = leg["leg_id"]
                if prior:
                    return lid in legs
                parent = leg["risk_basis"].get("parent")
                return lid in legs or (lid not in blocked and not (parent and any(
                    x == parent or x.startswith(parent + ":") for x in blocked)))

            target = {**target, **{k: [x for x in target.get(k) or () if keep(x)] for k in ("positions", "pending")}}
        return plan_diff(target, legs, retired, syminfo,
                         self.cfg.symbol_map, strat.base_lots if strat.sizing == "fixed" else None,
                         sid in self.frozen, sizer=self._sizer(strat), now=self.now())

    def _log_plan(self, sid, actions, notes, dry, paper=False, close_all=None):
        seq = (self.targets.get(sid) or {}).get("seq") if close_all is None else self.flatten[sid]["seq"]
        slim = [{k: v for k, v in a.items() if k != "sizing"} for a in actions]     # 手數輸入另記在風控決定裡
        h = hashlib.sha256(json.dumps([seq, slim, notes, dry] + ([True] if paper else []), sort_keys=True).encode()).hexdigest()[:16]
        if self.plan_hash.get((sid, paper)) != h:
            data = {"seq": seq, "dry": dry, "actions": slim, "notes": notes, "hash": h}
            if paper:
                data["paper"] = True
            if close_all is not None:
                data["close_all"] = close_all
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
        cfg = self._accounting_cfg(paper=True)
        if not cfg.strategies:
            return
        synth = self.paper.synthetic_book(book, magic)
        for kind, sid, data in self.paper.risk.observe(synth, now, cfg, self._quotes(book)):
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
            seq = self.targets[sid]["seq"]
            todo = []
            for a in actions:                    # 先去掉已成交的，再過風控：成交的 todo[0] 若是新增風險，一定判過
                if (sid, seq, a["leg_id"], a["action"]) in self.paper.done:
                    notes.append(f"{a['leg_id']} {a['action']} 這一版目標已在紙上成交過，不重做（等下一份目標）")
                else:
                    todo.append(a)
            todo, notes = self._risk_filter(strat, todo, notes, live=True, paper=True)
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

    def _accounting_cfg(self, paper=False):
        # 結束切換後也要保留兩本帳各自已實現的損益，不讓切模式本身製造回撤或抹掉虧損。
        return dataclasses.replace(self.cfg, strategies={
            p: s for p, s in self.cfg.strategies.items() if s.paper == paper or s.strategy_id in self._carry})

    def _risk_book(self, book):
        transitioned = {s.magic: s.strategy_id for s in self.cfg.paper_strategies().values()
                        if s.strategy_id in self._carry}
        if not transitioned:
            return book
        return {**book, **{k: [o for o in book[k] if o["magic"] not in transitioned
                               or self._live_tickets.get(o["ticket"]) == transitioned[o["magic"]]]
                           for k in ("orders", "closed")}}

    def _observe_risk(self, book, now):
        for kind, sid, data in self.risk.observe(self._risk_book(book), now, self._accounting_cfg(), self._quotes(book),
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
                    why = "當日虧損（已實現＋持倉浮虧）達熔斷線（下一個 UTC 日自動解除）"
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
            if strat.entry_cap is not None:
                s["entry_cap"] = {"max_lots": strat.entry_cap[0], "max_risk_pct": strat.entry_cap[1]}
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
            sid = owner.get(o["magic"])
            if sid is not None and not self.owns_order(sid, o["ticket"]):
                sid = None
            if (sid is not None) == unmanaged:
                continue
            sym = inv.get(o["sym"], o["sym"])
            pos = o["type"] in (0, 1)
            q = quotes.get(sym)
            mark = (q["bid"] + q["ask"]) / 2 if (pos and q) else o["open_price"]
            it = {"ref": f"#{o['ticket']}", "sym": sym, "side": "long" if o["type"] in (0, 2, 4) else "short",
                  "kind": "position" if pos else "pending", "lots": o["lots"], "entry": o["open_price"],
                  "sl": o["sl"], "mark": mark, "owner": sid, "fx_next": sid in fxn}
            if unmanaged:
                it["magic"] = o["magic"]
            elif groups.get(o["ticket"]):
                it["group"] = groups[o["ticket"]]           # 分批的各段：倉位名額只算一個
            if not unmanaged and not o["sl"]:
                tsl = self._target_stop(sid, o["ticket"], o["open_price"], it["side"])
                if tsl:
                    it["target_sl"] = tsl                   # 券商端沒有止損：風險按單筆上限與目標止損距離的較大者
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

    def _target_stop(self, sid, ticket, entry, side) -> float | None:
        """這張系統票據對應的目標 leg 的止損（錨定的按成交價與止損距離算）；找不到或目標沒有止損 ⟹ None。"""
        lid = next((k for k, leg in self.legs.get(sid, {}).items() if leg["ticket"] == ticket), None)
        t = self.targets.get(sid) or {}
        want = next((x for x in (t.get("positions") or []) + (t.get("pending") or []) if x["leg_id"] == lid), None)
        if lid is None or want is None:
            return None
        a = (want.get("risk_basis") or {}).get("anchor") or {}
        if a.get("stop_distance"):
            return round(float(entry) - (1 if side == "long" else -1) * float(a["stop_distance"]), 10)
        return float(want["stop"]) if want.get("stop") else None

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
        c = self._accounting_cfg(paper)
        return [s.strategy_id for s in c.strategies.values()]

    def _system_now(self):
        """(系統單盈虧, 各策略浮動)：帳本已實現 + 當前快照浮動。"""
        flo, _ = floating_pnl(registered_positions(self._risk_book(self.book), self.live_cfg), self._quotes(), self.cfg.symbol_specs,
                              self.book["account"]["currency"])
        realized = self.risk.realized(self._sids())
        return round(sum(realized.values()) + sum(flo.values()), 6), flo

    def _tries(self, sid, seq, a):
        return [c for c in self.commands.values()
                if c["strategy"] == sid and c["seq"] == seq and c["leg_id"] == a["leg_id"] and c["action"] == a["action"]]

    def _issuable(self, sid, a):
        tries = self._tries(sid, self.targets[sid]["seq"], a)
        return not any(c["state"] in ("done", "rejected") for c in tries) \
            and sum(c["state"] != "cancelled" for c in tries) < self.cfg.timing.max_attempts

    def _risk_filter(self, strat, actions, notes, *, live, paper=False):
        """新增風險動作逐一過組合閘門；減倉類原樣放行。只判「這一輪會送的第一個」新增風險動作，
        其後的留到下一輪（屆時前一個已成在途保留額度）。paper=True：用紙上帳與紙上風控狀態判。"""
        sid = strat.strategy_id
        out = []
        seq = (self.targets.get(sid) or {}).get("seq")
        block = self.new_risk_block()
        if not paper:
            block = block or self._entry_hold(strat) or self.contract_block() or self.rules_block()
        elif self.contract_issues and any(a["risk"] in NEW_RISK for a in actions):
            notes.append(f"{self.contract_block()}：紙上照常成交，真倉策略此刻會停新增風險")
        for a in actions:
            if a["risk"] in NEW_RISK and block:
                notes.append(f"{a['leg_id']} {a['action']} 不送：{block}")
                continue
            # 每輪只送（紙上：只成交）第一個動作，排在後面的新增風險留到下一輪（屆時前一個已成交或在途）再判。
            # 調用方先去掉不會做的動作（已拒、已成交、不可交易）再進這裡 ⟹ 真正做的那個新增風險一定判過
            if a["risk"] not in NEW_RISK or out:
                out.append(a)
                continue
            gkey = (sid, seq, f"{sid}/{a['group']}", paper) if a.get("group") else None
            if gkey is not None and gkey in self.group_ok:
                a2, why = self._group_continue(strat, a, self.group_ok[gkey], paper)
                if why:
                    notes.append(f"{a['leg_id']} {a['action']} 不送：同組分批第一段已放行，但{why}；其餘各段不再開")
                else:
                    out.append(a2)                                # 同組整筆已放行：照放行時的手數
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

    def _group_continue(self, strat, a, ok, paper):
        """分批同組其餘各段：沿用第一段的放行，但每段開倉前重查全停、日虧鎖、熔斷、行情陳舊（人工全停與就緒已由
        new_risk_block 擋），手數照放行時記下的各段手數（不按當下淨值重算）。返回 (動作, None) 或 (None, 原因)。"""
        sid = strat.strategy_id
        risk = self.paper.risk if paper else self.risk
        if risk.halted is not None:
            return None, "帳戶回撤全停"
        if risk.daily_locked is not None and risk.daily_locked == risk.day:
            return None, "當日虧損鎖"
        br = risk.breaker_reason(sid)
        if br:
            return None, risk_text([br])
        sym = self._inv_map().get(a["sym"], a["sym"])
        q = risk.quotes.get(sym)
        if q is None or q["changed_at"] is None or self.now() - q["changed_at"] > self.risk_cfg.stale_market_s:
            return None, "行情陳舊或未確認"
        split = ok.get("split") if isinstance(ok, dict) else None
        rid = ok.get("id") if isinstance(ok, dict) else ok
        if not split:
            return {**a, "risk_decision": rid}, None             # 舊記錄（沒記各段手數）：照舊沿用
        if a["leg_id"] not in split:
            return None, f"{a['leg_id']} 不在放行時的分批（{'、'.join(sorted(split))}）裡"
        lots = float(split[a["leg_id"]])
        return {**a, "lots": lots, "base": lots, "risk_decision": rid}, None

    def rules_block(self) -> str | None:
        """帳戶跟隨模式：這個服務器的券商規則不是 hedging（含沒有探測結果）⟹ 停新增風險（減倉照送）。"""
        if not self.cfg.follow or self.probe_mode or self.rules_mode == "hedging":
            return None
        return f"券商規則未確認可對沖（{self.rules_note}）"

    def new_risk_block(self) -> str | None:
        """擋下一切新增風險的帳戶層狀態（真倉與紙上都擋；減倉照放）：人工全停、重啟／重連後尚未就緒。"""
        if self.manual_halt is not None:
            return f"人工全停新風險中（{self.manual_halt.get('reason')}）"
        return self.ready_note()

    def _log_decision(self, strat, a, inp, dec, live, paper=False):
        sid = strat.strategy_id
        key_of = [sid, a["leg_id"], a["action"]]
        key = digest([inp["action"]["seq"], a["lots"], a["sl"], a["price"], dec["accepted"], dec["reasons"],
                      live])[:16]
        if paper:
            must = dec["accepted"] and (sid, inp["action"]["seq"], a["leg_id"], a["action"]) not in self.paper.done
            if not must and self.paper.risk.last_decision.get(tuple(key_of)) == key:
                return None
            data = {"key_of": key_of, "key": key, "live": False, "paper": True, "inputs": inp, "decision": dec}
            if a.get("group_split"):
                data["group_split"] = a["group_split"]
            return self._emit("paper_decision", sid, None, data)
        must = live and dec["accepted"] and self._issuable(sid, a)
        if not must and self.risk.last_decision.get(tuple(key_of)) == key:
            return None
        data = {"key_of": key_of, "key": key, "live": live, "inputs": inp, "decision": dec}
        if a.get("group_split"):
            data["group_split"] = a["group_split"]
        return self._emit("risk_decision", sid, None, data)

    def resume(self, reason, strategy=None, by="cli") -> tuple[bool, str]:
        """人工恢復：不給 strategy ⟹ 解除人工全停（halt／全部平倉設的；未完成的全部平倉一併中止）與全帳戶回撤全停
        （系統單盈虧的峰值重設為現值）；給 strategy ⟹ 解除它的連虧熔斷（之前的虧損不再計入）與最大回撤熔斷
        （峰值重設為當下權益），不動人工全停。日虧熔斷與當日虧損鎖不由此解除，下一個 UTC 日自動解除。"""
        with self.lock:
            if not isinstance(reason, str) or not reason.strip():
                return False, "恢復必須附原因"
            if strategy is None:
                done = []
                if self.manual_halt is not None:
                    aborted = sorted(self.flatten)
                    self._emit("manual_resume", None, None, {"reason": reason.strip(), "by": by,
                                                             "halt": self.manual_halt, "aborted_close_all": aborted})
                    done.append("解除人工全停" + (f"（未完成的全部平倉中止：{'、'.join(aborted)}）" if aborted else ""))
                if self.risk.halted is None:
                    return (True, "；".join(done)) if done else (False, "帳戶沒有全停")
                if self.risk.last_equity is None or self.book is None:
                    return (bool(done), "；".join(done + ["回撤全停未解除：尚未收到 EA 淨值"]))
                system, _ = self._system_now()
                self._emit("risk_resume", None, None, {"scope": "account", "reason": reason.strip(), "by": by,
                                                       "equity": self.risk.last_equity, "system": system,
                                                       "previous_peak": self.risk.sys_peak,
                                                       "halt": self.risk.halted})
                return True, "；".join(done + [f"全帳戶恢復新增風險；系統單盈虧峰值重設為現值 {system}"])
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
            data, msg = resume_payload(have, last, curve, self.risk.last_equity, self.risk.strat_peak.get(strategy))
            self._emit("risk_resume", strategy, None, {"scope": strategy, "reason": reason.strip(), "by": by, **data})
            return True, f"{strategy} {msg}"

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
        data, msg = resume_payload(have, last, curve, pr.last_equity, pr.strat_peak.get(sid))
        self._emit("paper_risk", sid, None, {"kind": "risk_resume", "data": {
            "scope": sid, "reason": reason, "by": by, **data}})
        return True, f"{sid}（紙上）{msg}"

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
        if self._modes.get(sid) and a["action"] in ("open", "pending"):
            return None
        seq = self.targets[sid]["seq"] if seq is None else seq
        if sid != PROBE and (a["risk"] in NEW_RISK or a["action"] in ("open", "pending")):
            route = self.cfg.by_strategy().get(sid)
            why = self._entry_check(route, a, seq)
            if why or route.magic != (magic or strat.magic) or route.pipeline != strat.pipeline:
                self.alert(why or "下單編號或管道已變更，不新增風險", sid)
                return None
        tries = self._tries(sid, seq, a)
        if any(c["state"] in ("done", "rejected") for c in tries):
            return None                       # 這一版目標已執行或已被拒：等下一份目標
        attempt = len(tries)
        counted = sum(c["state"] != "cancelled" for c in tries)      # 送出前被取消的（全停等）不算一次嘗試
        if counted >= self.cfg.timing.max_attempts:
            self.alert(f"{a['action']} {a['leg_id']} 已試 {counted} 次仍未確認執行；停手等人工", sid)
            if sid != PROBE:
                self.freeze(sid, f"{a['leg_id']} 動作反覆未確認")
            return None
        cid = cid_for(sid, seq, a["leg_id"], a["action"], attempt, self.journal.cid_salt)
        while cid in self.commands:            # 極少見的撞號（例如取消後重發）：換下一個 attempt 號
            attempt += 1
            cid = cid_for(sid, seq, a["leg_id"], a["action"], attempt, self.journal.cid_salt)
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
            late = cmd["state"] == "lost" and cmd.get("withdrawn") and cmd["deliveries"]
            if (cmd["state"] != "unknown" and not late) or self.book_at <= cmd["deadline"] + self.cfg.timing.unknown_grace_s:
                continue
            c = cmd["cid"]
            hit = done.get(c)
            ticket = hit["ticket"] if hit else 0
            status = hit["status"] if hit else None
            if hit is None and cmd["action"] in ("open", "pending"):
                for o in book["orders"] + book["closed"]:
                    if c in o["comment"] and (not late or o["magic"] == cmd["magic"]):
                        ticket, status = o["ticket"], "done"
                        break
            if status is None:
                if not late:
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
        issues, orphans, stop_missing = [], [], []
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
                    if rest is None and leg.get("rest_of") == t:
                        # 我方部分平倉後 EA 沒回報剩餘票、註釋也不是 from #…：按同品種、同方向、同開倉價、手數＝剩餘量認領
                        pt = next((s["point"] for s in book["symbols"] if s["sym"] == leg["sym"]), 1e-5)
                        cands = [x for x in mine.values() if x["ticket"] not in mapped and x["sym"] == leg["sym"]
                                 and x["type"] == leg["otype"] and abs(x["open_price"] - leg["price"]) < pt / 2
                                 and abs(x["lots"] - leg["lots"]) < 1e-9]
                        if len(cands) == 1:
                            rest = cands[0]
                    if rest is not None:
                        self._emit("leg_update", sid, None, {"leg_id": lid, "fields": {
                            "ticket": rest["ticket"], "lots": rest["lots"], "rest_of": None},
                            "why": f"部分平倉換票 #{t}→#{rest['ticket']}"})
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
                    if sid in self._draining:
                        self.freeze(sid, f"票據 #{t} 消失且無歷史，未確認出場")
                        continue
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
                if not o["sl"] and leg["sl"]:
                    # 券商端沒有止損（市價成交後還沒補、補止損失敗）：同步成 0 讓補差立刻補送目標止損；
                    # 不凍結（這是要馬上修的狀態，不是歸屬不明），風控按單筆上限／目標止損計，超過一個週期告警。
                    fields["sl"] = 0.0
                    stop_missing.append(t)
                elif abs(o["sl"] - leg["sl"]) >= pt / 2:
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
                bound = legs.get(cmd["leg_id"]) if cmd is not None else None
                if cmd is not None and cmd["action"] in ("open", "pending") and bound is not None \
                        and bound["ticket"] != t and bound["ticket"] in mine:
                    # 同一條 leg 在券商端有兩張帶 cid 註釋的活票：不來回改綁，凍結等人工
                    issues.append(f"{sid} {cmd['leg_id']}：同一條 leg 有兩張活票 #{bound['ticket']}、#{t}")
                    self.freeze(sid, f"{cmd['leg_id']} 同時對應兩張活票 #{bound['ticket']}、#{t}")
                    continue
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
                if sid in self._draining:
                    orphans.append({"ticket": t, "sym": o["sym"], "magic": o["magic"], "lots": o["lots"]})
                    continue
                issues.append(f"{sid}：#{t} 帶本策略 magic 但不在帳本")
                self.freeze(sid, f"出現不在帳本的票據 #{t}")
        if orphans and [o["ticket"] for o in orphans] != [o["ticket"] for o in self.orphans]:
            self.alert(f"孤兒票據（無法確認歸屬，只報告不動）：{[o['ticket'] for o in orphans]}")
        self.orphans = orphans
        result = {"why": why, "ok": not issues, "issues": issues, "orphans": len(orphans), "boot": book["boot"]}
        if stop_missing:
            result["stop_missing"] = stop_missing
        if result != self.last_reconcile_result or why != "periodic":
            self.journal.append(now, "reconcile", None, None, result)
        self.last_reconcile_result = result
        self.last_reconcile = now
        self.reconciled_boot = book["boot"]
        return result

    # ── 狀態檔 ─────────────────────────────────────────
    def _converged(self, strat):
        sid = strat.strategy_id
        if self.book is None or self.target_hold(sid) is not None:
            return None
        if sid in self._draining:
            if not self.legs.get(sid) or any(leg["kind"] == "pending" for leg in self.legs[sid].values()):
                return False
            if self.plan_for(dataclasses.replace(strat, mode="live"))[0]:
                return False
        return not self.plan_for(strat)[0]

    def status(self) -> dict:
        now = self.now()
        self.send_gates()
        strategies = {}
        for pipe, s in self.cfg.strategies.items():
            sid = s.strategy_id
            t = self.targets.get(sid)
            rb = self.paper.risk if s.paper else self.risk
            strategies[sid] = {
                **self.transition_status(sid),
                "pipeline": pipe, "magic": s.magic, "enabled": s.enabled, "base_lots": s.base_lots,
                "mode": s.mode, "sizing": s.sizing, "priority": s.priority, "engine": t and t.get("engine"),
                "breaker": rb.breakers.get(sid) or None, "last_refusal": rb.last_refusal.get(sid),
                "stats": rb.strategy_stats(s),
                "frozen": self.frozen.get(sid), "target_seq": t and t["seq"], "target_status": t and t["status"],
                "superseded_seq": self.superseded.get(sid), "closing_all": sid in self.flatten,
                "valid_until": t and t["valid_until"], "hold": self.target_hold(sid),
                "legs": (self.paper.legs if s.paper else self.legs).get(sid, {}),
                "retired": sorted((self.paper.retired if s.paper else self.retired).get(sid, ())),
                "active_commands": [c["cid"] for c in self.commands.values()
                                    if c["strategy"] == sid and c["state"] in ACTIVE],
                "notes": self.notes.get(sid, []),
                "converged": self._converged(s),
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
            "halt": self.manual_halt,
            "ready": {"ready": self.ready_note() is None, "why": self.ready["why"], "fresh_books": self.ready["count"],
                      "at": None if self.ready["at"] is None else iso(self.ready["at"]), "note": self.ready_note()},
            "close_all": {"last": self.close_all_last, "in_progress": sorted(self.flatten),
                          "pending_requests": [{"expires_utc": r["expires_utc"], "reason": r["reason"]}
                                               for _, r in sorted(self.close_all_reqs.items())
                                               if r["confirmed"] is None and r["expires_at"] >= now]},
            "stopless": [{"ticket": t, "age_s": round(now - since, 1)} for t, since in sorted(self.stopless.items())],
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
