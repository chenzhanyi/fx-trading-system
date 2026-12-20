"""E4 工作站下單網關：按電腦走、跟隨 MT4 當下登入的帳戶（設計：docs/工作站自治執行設計草案-2026-12-13.md §13）。

執行器內的一個元件（與包管理器並列，不另起進程）。成熟的網關（fx.live.gateway.Gateway，P3–P5 在 Demo02 驗收）
原樣搬進來，外面只加一層「帳戶跟隨」：

- 埠 80 的 v2 三條路徑（fx.edge.server）交給 ``handle``：先嚴格校驗，取信封裡的帳戶身份（服務器、帳號、demo/real），
  交給**該帳號自己的**網關。每個帳號一本帳與一份風控狀態：``<edge root>/gateway/<帳號>/``（journal.sqlite、
  status.json、published.json、account.json）。
- 換帳號（信封的帳號變了）⟹ 新帳號的網關從「等快照 → 對賬 → 就緒」重新開始（新帳號第一次出現就新建一本帳）；
  舊帳號的帳與網關留著（倉位留在原帳戶，券商端止損止盈照常），換回來時照帳本對賬續管。兩本帳都記
  ``account_switch``／``account_left``。
- 回執按 cid 找回發出它的那本帳（EA 換帳號後可能用新帳號的信封回報舊帳號的指令）。
- 每條指令帶 ``acct``（EA 2.04 與當下帳號不符 ⟹ -8 拒絕，網關把它當作確定沒執行）。
- 策略與路由參數取自策略包（包管理器的 ``routing_entries``：magic、sizing、base_lots、max_lots、priority、
  max_drawdown_pct；mode exec ⟹ 真送、paper ⟹ 紙上帳），風控數值取自生效中的包的 ``risk``；
  config/live_routing.yaml 只取券商品種名、探測用 magic 與券商合約覆寫（策略段與帳戶白名單不用）。
  路由或風控數值變了 ⟹ 各帳號的網關重建（重放帳本），重新對賬、就緒後才新增風險。
- 目標：``<edge root>/live_targets/<pipeline>/targets.jsonl``（包管理器的產出）。
- 券商規則按服務器取 ``config/broker_rules/<服務器>.json``；不是 hedging（含沒有探測結果）⟹ 停新增風險並告警，
  減倉照送。檔案每輪重讀（探測結果補上後即生效）。
- 真倉閘門：帳戶 demo ⟹ exec 條目照閘門送；real ⟹ 只有包管理器記著「該帳號已由總台簽名開啟」（ctl-arm-real）
  才送，否則照算照記、不送（「真倉未開啟」）。工作站總開關 ``edge.gateway.send_enabled`` 在兩者之上。
- 只動包內登記 magic 的票據；人手單、他人 EA 的票據永遠不動、不計額度（網關原有行為）。

回傳總台（寄件匣，執行器是唯一寫者）：
- ``kind="gateway_event"``、path=帳號：帳本事件（排除逐份快照、補差計劃、風控逐筆決定、峰值等高頻事件），
  body ``{"v":1,"workstation","login","id","at","kind","strategy","cid","data"}``；游標 published.json，崩潰後
  重送同一 id（總台按 (login, id) 去重）。
- ``kind="gateway_summary"``、path=帳號：帳戶摘要（帳號、demo/real、是否當下登入、真倉開啟、送單狀態、淨值、
  系統持倉、最近指令結果、風控狀態）；狀態變了就送（至少隔 2 秒），當下帳號另每 ``summary_every_s`` 秒送一份。

Windows：import 鏈不碰 fcntl（tests 有子進程檢查）。
"""
from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
from contextlib import closing
import threading
import time
from pathlib import Path

from ..bridge import protocol_v2 as P2
from ..bridge.protocol import ProtocolError
from ..live.gateway import ACTIVE, JOURNAL_FILE, Gateway, REAL_NOT_ARMED, load_broker_rules
from ..live.journal import iso
from ..live.risk_gate import RiskConfigError, digest, parse_risk
from ..live.routing import Account, GatewayConfig, RoutingError, Strategy, Timing, host_parts
from .outbox import OutboxError, atomic_write_json
from .package import is_drill
from .package_manager import ManagerError

EVENT_KIND = "gateway_event"
SUMMARY_KIND = "gateway_summary"
KINDS = (EVENT_KIND, SUMMARY_KIND)
# 不送回總台的帳本事件（高頻或很大；總台要看的是結果、告警、狀態變化）
UNPUBLISHED = frozenset({"book", "deliver", "plan", "risk_decision", "paper_decision", "risk_peak", "sys_peak",
                         "strategy_peak", "risk_day", "sys_day", "target"})
PUBLISH_BATCH = 200
EVENT_BODY_MAX = 64 * 1024
SUMMARY_MIN_GAP_S = 2.0
LOGIN_DIR_RE = re.compile(r"[1-9][0-9]{0,9}")
UNAVAILABLE = {"ok": False, "error": "本機下單網關暫時不可用"}
SEND_LABELS = {"sending": "可送單", "real_unarmed": REAL_NOT_ARMED, "disabled": "總開關關閉（只算不送）",
               "no_book": "沒有新鮮的帳戶快照", "dry": "暫不送單"}


def _canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      default=str).encode("utf-8")


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _ledger_account(directory: Path) -> dict:
    """The append-only journal owns the numeric account directory, even if account.json is lost."""
    login = int(directory.name)
    meta = _read_json(directory / "account.json")
    valid = (type(meta.get("login")) is int and meta["login"] == login
             and isinstance(meta.get("server"), str) and bool(meta["server"].strip()))
    path = directory / JOURNAL_FILE
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT data FROM events WHERE kind='gateway_start' ORDER BY id")
            server = None
            for raw, in rows:
                account = json.loads(raw)["account"]
                value = account["server"]
                if (type(account["login"]) is not int or account["login"] != login
                        or not isinstance(value, str) or not value.strip() or server not in (None, value)):
                    raise ValueError("帳本身分不一致")
                server = value
        if server is None:
            raise ValueError("帳本沒有可核對的身分")
        if not valid or meta["server"] != server:
            # Never infer a trading mode. Only the original server may supply a new observation.
            return {"login": login, "server": server}
    if not valid:
        raise ValueError("無法核對原帳戶")
    return meta


class EdgeGateway:
    def __init__(self, root: Path, outbox, packages, *, routing_file: Path, rules_dir: Path, send_enabled: bool,
                 workstation: str | None = None, symbols: dict | None = None, timing: Timing | None = None,
                 now=time.time, summary_every_s: float = 60.0):
        """root：edge 根目錄；outbox：執行器的寄件匣（寫者）；packages：包管理器（routing_entries／risk_values／
        real_armed）。routing_file 讀不了 ⟹ RoutingError（執行器記注意事項，v2 照舊回 503）。"""
        self.root = Path(root)
        self.dir = self.root / "gateway"
        self.targets_dir = self.root / "live_targets"
        self.outbox, self.packages, self.now = outbox, packages, now
        self.rules_dir = Path(rules_dir)
        self.send_enabled = bool(send_enabled)
        self.workstation = workstation
        self.timing = timing or Timing()
        self.summary_every_s = float(summary_every_s)
        self.parts = host_parts(routing_file, symbols)
        # Package publication and the final delivery check must be serialized.
        self.lock = getattr(packages, "route_lock", None) or threading.RLock()
        self.identity_errors: set[int] = set()
        self.gateways: dict[int, Gateway] = {}
        self.accounts: dict[int, dict] = {}
        self.current: int | None = None
        self.error: str | None = None
        self.publish_error: str | None = None
        self._route_sig = None
        self._strategies: dict = {}
        self._risk = None
        self._rules_sig: dict[int, tuple] = {}
        self._armed_seen: dict[int, bool] = {}
        self._summary_key: dict[int, str] = {}
        self._summary_at: dict[int, float] = {}
        self.dir.mkdir(parents=True, exist_ok=True)
        cur = _read_json(self.dir / "current.json").get("login")
        self.current = cur if isinstance(cur, int) and not isinstance(cur, bool) else None
        for p in sorted(self.dir.iterdir()):
            if p.is_dir() and LOGIN_DIR_RE.fullmatch(p.name):
                try:
                    self.accounts[int(p.name)] = _ledger_account(p)
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                    self.identity_errors.add(int(p.name))
        with self.lock:
            self._refresh(force=True)
            for login in sorted(self.accounts):
                self._open(login)

    # ── 路由（來自策略包）────────────────────────────────
    def _route(self) -> tuple[dict, object]:
        if getattr(self.packages, "fatal", None):
            raise ManagerError("策略包狀態無法核對")
        entries = self.packages.routing_entries()
        strategies = {}
        for p, e in sorted(entries.items()):
            binding, cap = e.get("account_binding"), e.get("entry_cap")
            strategies[p] = Strategy(
                account_binding=(binding["server"], tuple(binding["logins"])) if binding else None,
                entry_cap=(float(cap["max_lots"]), float(cap["max_risk_pct"])) if cap else None,
                retired_exit=bool(e.get("role") == "retiring" and e.get("retired_done") and (binding or cap)),
                entry_hold="條目已退役，不新增風險" if e.get("role") == "retiring" and (binding or cap) else None,
                strategy_id=e["strategy_id"], pipeline=p, magic=int(e["magic"]), enabled=True,
                base_lots=float(e["base_lots"]), sizing=e["sizing"], priority=int(e["priority"]),
                max_lots=None if e["max_lots"] is None else float(e["max_lots"]),
                max_drawdown_pct=None if e["max_drawdown_pct"] is None else float(e["max_drawdown_pct"]),
                mode="live" if e["mode"] == "exec" else "paper")
        try:
            risk = parse_risk(self.packages.risk_values())
        except RiskConfigError as exc:
            raise RoutingError(f"生效中的策略包風控數值不合法：{exc}") from None
        return strategies, risk

    def _refresh(self, force: bool = False):
        """路由或風控數值變了 ⟹ 各帳號的網關重建（帳本重放）。出錯 ⟹ 保留現有的網關，記錯誤。"""
        try:
            strategies, risk = self._route()
        except (RoutingError, ManagerError, KeyError, TypeError, ValueError, OSError) as exc:
            self.error = f"{exc}"
            return
        self.error = None
        sig = digest([[p, list(dataclasses.astuple(s))] for p, s in sorted(strategies.items())]
                     + [digest(risk.normalized())])
        if sig == self._route_sig and not force:
            return
        self._route_sig = None
        self._strategies, self._risk = strategies, risk
        for login in list(self.gateways):
            self._open(login)
        self._route_sig = sig

    def _cfg(self, login: int) -> GatewayConfig:
        acc = self.accounts[login]
        # Keep the original magic and route for reduction and position servicing.
        strategies = {}
        for pipe, strategy in self._strategies.items():
            hold = strategy.binding_block(acc["server"], login, real=acc.get("trade_mode") != "demo")
            strategies[pipe] = dataclasses.replace(strategy, entry_hold=hold) if hold else strategy
        return GatewayConfig(
            send_enabled=self.send_enabled,
            account=Account(id=str(login), server=acc["server"], login=login, require_demo=False),
            strategies=strategies, symbol_map=dict(self.parts["symbol_map"]),
            probe_symbol=self.parts["probe_symbol"], probe_magics=tuple(self.parts["probe_magics"]),
            directory=self.dir / str(login), rules_dir=self.rules_dir, targets_dir=self.targets_dir,
            timing=self.timing, risk=self._risk, symbol_specs=dict(self.parts["symbol_specs"]),
            follow=True, real_armed=self.packages.real_armed)

    def _open(self, login: int):
        old = self.gateways.pop(login, None)
        if old is not None:
            old.write_status(force=True)
            old.close()
        exits = getattr(self.packages, "completed_exits", dict)()
        gw = Gateway(self._cfg(login), now=self.now, completed_exits=exits)
        self.gateways[login] = gw
        for s in gw.cfg.live_strategies().values():
            if s.entry_hold:
                gw.alert(s.entry_hold, s.strategy_id)
        self._rules_sig.pop(login, None)
        self._check_rules(login, gw)
        return gw

    # ── 帳戶跟隨 ─────────────────────────────────────────
    def _observe(self, obj) -> Gateway:
        login, server = obj["account"]["login"], obj["source"]["server"]
        mode = obj["account"]["trade_mode"]
        now = self.now()
        acc = self.accounts.get(login)
        mode_changed = acc is not None and acc.get("trade_mode") != mode
        if acc is None or mode_changed:
            acc = {**(acc or {"login": login, "server": server, "first_seen": iso(now)}), "trade_mode": mode}
            self.accounts[login] = acc
            atomic_write_json(self.dir / str(login) / "account.json", acc)
        gw = self._open(login) if mode_changed else self.gateways.get(login) or self._open(login)
        if login != self.current:
            prev = self.current
            data = {"from": prev, "to": login, "server": server, "trade_mode": mode}
            gw.journal.append(now, "account_switch", None, None, data)
            gw.alert(f"MT4 換登到帳號 {login}（{'模擬帳戶' if mode == 'demo' else '真倉'}）：從等快照、對賬、就緒重新開始",
                     journal=False)
            if prev is not None and prev in self.gateways:
                self.gateways[prev].mark_book_stale()
                self.gateways[prev].journal.append(now, "account_left", None, None, data)
                self.gateways[prev].alert(f"MT4 已換登到帳號 {login}：這個帳號的倉位留在原帳戶，換回來時照帳本對賬續管",
                                          journal=False)
            self.current = login
            atomic_write_json(self.dir / "current.json", {"login": login, "since": iso(now), "previous": prev})
        return gw

    def handle(self, path: str, body: bytes) -> tuple[int, dict]:
        kind = P2.PATHS.get(path)
        if kind is None:
            return 404, {"ok": False, "error": "沒有這個路徑"}
        try:
            obj = P2.parse_json(body)
            P2.validate(kind, obj)
        except ProtocolError as e:
            return e.status, {"ok": False, "error": e.reason}
        with self.lock:
            # Books and results can enqueue a command before the next tick too.
            self._refresh()
            if not self._strategies and self.error:
                existing = self.gateways.get(obj["account"]["login"])
                if existing is None or not existing.cfg.strategies:
                    return 503, dict(UNAVAILABLE)
            login = obj["account"]["login"]
            known = self.accounts.get(login)
            if login in self.identity_errors or (known and known["server"] != obj["source"]["server"]):
                if self.current in self.gateways:
                    self.gateways[self.current].mark_book_stale()
                if login in self.identity_errors:
                    return 503, dict(UNAVAILABLE)
                # The existing journal, CID receipts and wire identity are
                # keyed by numeric login. Do not merge a different server.
                gw = self.gateways.get(login) or self._open(login)
                gw.mark_book_stale()
                if kind == "book":
                    return 200, gw.handle_obj(kind, obj)  # Logs identity mismatch.
                return 200, {"ok": True, "commands" if kind == "commands" else "acked": []}
            gw = self._observe(obj)
            gw.route_unavailable = bool(self.error)
            if kind != "results":
                return 200, gw.handle_obj(kind, obj)
            groups: dict[int, list] = {}
            for r in obj["results"]:                # 回執按 cid 找回發出它的那本帳
                owner = next((lg for lg, g in self.gateways.items() if r["cid"] in g.commands), self.current)
                groups.setdefault(owner, []).append(r)
            acked = []
            for owner, rs in sorted(groups.items(), key=lambda kv: kv[0] != self.current):
                acked += self.gateways[owner].handle_obj("results", {**obj, "results": rs})["acked"]
            return 200, {"ok": True, "acked": acked}

    # ── 週期工作（執行器主循環）──────────────────────────
    def tick(self):
        with self.lock:
            self._refresh()
            for login, gw in sorted(self.gateways.items()):
                try:
                    gw.route_unavailable = bool(self.error)
                    self._check_rules(login, gw)
                    self._check_armed(login, gw)
                    gw.tick()
                except Exception as exc:  # noqa: BLE001 - 一個帳號的網關出錯不擋別的
                    gw.alert(f"網關週期工作出錯：{type(exc).__name__}: {exc}", journal=False)
            self.publish()

    def _check_rules(self, login: int, gw: Gateway):
        path = self.rules_dir / f"{gw.cfg.account.server}.json"
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if self._rules_sig.get(login, "?") == sig:
            return
        self._rules_sig[login] = sig
        gw.rules_mode, gw.rules_note = load_broker_rules(gw.cfg)
        gw.journal.append(self.now(), "broker_rules", None, None, {"server": gw.cfg.account.server,
                                                                   "mode": gw.rules_mode, "note": gw.rules_note})
        if gw.rules_mode != "hedging":
            gw.alert(f"券商規則：{gw.rules_note}；停新增風險（減倉照送）")

    def _check_armed(self, login: int, gw: Gateway):
        armed = bool(self.packages.real_armed(login))
        if self._armed_seen.get(login) == armed:
            return
        first = login not in self._armed_seen
        self._armed_seen[login] = armed
        if first and not armed:
            return
        gw.journal.append(self.now(), "real_arm_state", None, None, {"login": login, "armed": armed})
        gw.alert(f"真倉帳號 {login} 已{'開啟送單' if armed else '撤銷送單（只算不送）'}")

    # ── 回傳總台 ─────────────────────────────────────────
    def publish(self):
        for login, gw in sorted(self.gateways.items()):
            try:
                self._publish_events(login, gw)
                self._publish_summary(login, gw)
                self.publish_error = None
            except (OutboxError, OSError) as exc:
                self.publish_error = f"{type(exc).__name__}: {exc}"
                return

    def _publish_events(self, login: int, gw: Gateway):
        cur_path = self.dir / str(login) / "published.json"
        done = _read_json(cur_path).get("id", 0)
        if not isinstance(done, int):
            done = 0
        while True:
            evs = gw.journal.events_after(done, PUBLISH_BATCH)
            if not evs:
                return
            last = done
            try:
                for ev in evs:
                    if ev["kind"] not in UNPUBLISHED:
                        body = {"v": 1, "workstation": self.workstation, "login": login, "id": ev["id"],
                                "at": iso(ev["at"]), "kind": ev["kind"], "strategy": ev["strategy"],
                                "cid": ev["cid"], "data": ev["data"]}
                        raw = _canonical(body)
                        if len(raw) > EVENT_BODY_MAX:
                            raw = _canonical({**body, "data": {"truncated": True, "bytes": len(raw)}})
                        self.outbox.append(EVENT_KIND, str(login), raw, self.now())
                    last = ev["id"]
            finally:
                if last != done:
                    atomic_write_json(cur_path, {"id": last, "at": iso(self.now())})
            done = last
            if len(evs) < PUBLISH_BATCH:
                return

    def send_state(self, gw: Gateway) -> tuple[str, str]:
        book = gw.book
        if book is None or self.now() - gw.book_at > gw.cfg.timing.stale_book_s:
            return "no_book", SEND_LABELS["no_book"]
        if book["account"]["trade_mode"] != "demo" and not self.packages.real_armed(gw.cfg.account.login):
            return "real_unarmed", SEND_LABELS["real_unarmed"]
        if not gw.cfg.send_enabled:
            return "disabled", SEND_LABELS["disabled"]
        gates = gw.send_gates()
        if not gates:
            return "sending", SEND_LABELS["sending"]
        return "dry", gates[0]

    def account_summary(self, login: int) -> dict:
        gw = self.gateways[login]
        acc = self.accounts.get(login) or {}
        book = gw.book
        code, label = self.send_state(gw)
        owner = {s.magic: s.strategy_id for s in gw.live_cfg.strategies.values()}
        positions, foreign = [], 0
        for o in (book or {}).get("orders") or []:
            if o["magic"] in owner and gw.owns_order(owner[o["magic"]], o["ticket"]):
                positions.append({"ticket": o["ticket"], "sym": o["sym"], "type": o["type"], "lots": o["lots"],
                                  "open_price": o["open_price"], "sl": o["sl"], "tp": o["tp"],
                                  "strategy": owner[o["magic"]]})
            else:
                foreign += 1
        results = sorted((c for c in gw.commands.values() if c.get("result") is not None),
                         key=lambda c: c.get("finished_at") or 0)[-10:]
        risk = gw.risk
        exec_n = sum(1 for s in gw.cfg.strategies.values() if not s.paper)
        return {
            "v": 1, "workstation": self.workstation, "at": iso(self.now()), "login": login,
            "server": acc.get("server"), "trade_mode": acc.get("trade_mode"), "current": login == self.current,
            "armed": bool(self.packages.real_armed(login)), "send_enabled": gw.cfg.send_enabled,
            "send_state": code, "send_label": label, "gate_reasons": list(gw.gate_reasons),
            "new_risk_block": gw.new_risk_block() or gw.contract_block() or gw.rules_block(),
            "rules": {"mode": gw.rules_mode, "note": gw.rules_note},
            "ea": None if book is None else {"last_book_at": iso(gw.book_at), "boot": book["boot"],
                                             "ea_version": book["ea"], "terminal": book["terminal"]},
            "funds": None if book is None else dict(book["funds"]),
            "currency": None if book is None else book["account"]["currency"],
            "positions": positions, "foreign_tickets": foreign,
            "strategies": {s.strategy_id: {"pipeline": p, "mode": "exec" if not s.paper else "paper",
                                           **gw.transition_status(s.strategy_id),
                                           **({"entry_hold": s.entry_hold} if not s.paper and s.entry_hold else {}),
                                           "magic": s.magic, "frozen": gw.frozen.get(s.strategy_id),
                                           "legs": len((gw.paper.legs if s.paper else gw.legs).get(s.strategy_id)
                                                       or {})}
                           for p, s in sorted(gw.cfg.strategies.items())},
            "exec_strategies": exec_n,
            "commands": {"active": sum(1 for c in gw.commands.values() if c["state"] in ACTIVE),
                         "recent": [{"cid": c["cid"], "strategy": c["strategy"], "action": c["action"],
                                     "leg_id": c["leg_id"], "status": c["result"]["status"],
                                     "err": c["result"]["err"], "ticket": c["result"]["ticket"],
                                     "state": c["state"],
                                     "at": None if c.get("finished_at") is None else iso(c["finished_at"])}
                                    for c in results]},
            "risk": {"manual_halt": gw.manual_halt, "halted": risk.halted, "daily_locked": risk.daily_locked,
                     "breakers": {k: v for k, v in risk.breakers.items() if v}},
            "ready": gw.ready_note() is None, "ready_note": gw.ready_note(),
            "alerts": gw.alerts[:5],
        }

    def _publish_summary(self, login: int, gw: Gateway):
        s = self.account_summary(login)
        key = digest({k: s[k] for k in ("current", "trade_mode", "armed", "send_enabled", "send_state",
                                         "gate_reasons", "new_risk_block", "rules", "foreign_tickets", "risk",
                                         "ready", "exec_strategies", "strategies")}
                     | {"positions": [(p["ticket"], p["lots"], p["sl"], p["tp"]) for p in s["positions"]],
                        "results": [c["cid"] for c in s["commands"]["recent"]],
                        "alert": (s["alerts"][0]["msg"] if s["alerts"] else None)})
        now = self.now()
        last = self._summary_at.get(login)
        changed = key != self._summary_key.get(login)
        due = login == self.current and (last is None or now - last >= self.summary_every_s)
        if not (due or (changed and (last is None or now - last >= SUMMARY_MIN_GAP_S))):
            return
        self.outbox.append(SUMMARY_KIND, str(login), _canonical(s), now)
        self._summary_key[login], self._summary_at[login] = key, now
        atomic_write_json(self.dir / str(login) / "summary.json", s)

    # ── 狀態 ─────────────────────────────────────────────
    def summary(self) -> dict:
        with self.lock:
            accounts = {}
            for login, gw in sorted(self.gateways.items()):
                code, label = self.send_state(gw)
                accounts[str(login)] = {"server": (self.accounts.get(login) or {}).get("server"),
                                        "trade_mode": (self.accounts.get(login) or {}).get("trade_mode"),
                                        "armed": bool(self.packages.real_armed(login)), "send_state": code,
                                        "send_label": label, "current": login == self.current}
            return {"enabled": True, "send_enabled": self.send_enabled, "current": self.current,
                    "accounts": accounts, "strategies": {p: {"strategy_id": s.strategy_id, "magic": s.magic,
                                                             "mode": "paper" if s.paper else "exec"}
                                                         for p, s in sorted(self._strategies.items())},
                    "error": self.error, "publish_error": self.publish_error}

    def _drill_retirement_confirmed(self, gw: Gateway, strategy: Strategy) -> bool:
        """退役回條只證明目標已清空。顯示時另核對綁定帳戶的券商票據、帳本與回執。"""
        if (not is_drill(strategy.pipeline) or not strategy.retired_exit
                or strategy.entry_hold != "條目已退役，不新增風險"):
            return False
        book = gw.book
        if (self.error or self.identity_errors or gw.route_unavailable or gw.identity_block
                or book is None or gw.book_at is None or gw.new_risk_block()):
            return False
        # 帳戶跟隨只能看到當下登入的帳戶。多帳號或未綁定的演練不能憑這份快照結案。
        if (book["account"]["login"] != self.current
                or strategy.account_binding != (book["source"]["server"], (self.current,))
                or not book["terminal"]["connected"] or not book["terminal"]["guard_ok"]):
            return False
        now = self.now()
        reconcile = gw.last_reconcile_result or {}
        if (not 0 <= now - gw.book_at <= gw.cfg.timing.stale_book_s
                or reconcile.get("ok") is not True or reconcile.get("boot") != book["boot"]
                or gw.last_reconcile is None or not gw.book_at - gw.cfg.timing.reconcile_s <= gw.last_reconcile <= now):
            return False

        sid = strategy.strategy_id
        if gw.last_effect.get(sid, 0) >= gw.book_at or len(book["orders"]) >= P2.MAX_ORDERS:
            return False
        for account in self.gateways.values():
            if (account.legs.get(sid) or sid in account.frozen or sid in account.flatten
                    or any(o["magic"] == strategy.magic for o in (account.book or {}).get("orders", ()))):
                return False
            # 換過綁定的條目可能在別本帳送過單。當下快照不能替該帳確認出場。
            for cmd in account.commands.values():
                if cmd["strategy"] != sid:
                    continue
                if cmd["state"] in ("cancelled", "lost") and cmd.get("deliveries") == 0:
                    continue
                if (account is not gw or cmd.get("result") is None
                        or (cmd["state"] not in P2.RESULT_STATUS and cmd["state"] != "cancelled")):
                    return False
        return True

    def warnings(self) -> list[str]:
        out = []
        if self.error:
            out.append(f"本機下單網關設定有誤：{self.error}")
        for login in sorted(self.identity_errors):
            out.append(f"帳號 {login} 的原帳本身分無法核對，已停止該帳號送單，請人工核實")
        if self.publish_error:
            out.append(f"下單網關回傳寫入失敗（下一輪重試）：{self.publish_error}")
        with self.lock:
            gw = self.gateways.get(self.current) if self.current is not None else None
            if gw is not None:
                code, label = self.send_state(gw)
                if code == "real_unarmed" and gw.live_cfg.strategies:
                    out.append(f"MT4 目前登入真倉（帳號 {self.current}）：{REAL_NOT_ARMED}，只算不送")
                out.extend(f"{s.strategy_id}：{s.entry_hold}" for s in gw.cfg.live_strategies().values()
                           if s.entry_hold and not self._drill_retirement_confirmed(gw, s))
                rb = gw.rules_block()
                if rb:
                    out.append(f"帳號 {self.current}：{rb}，停新增風險")
        return out

    def close(self):
        with self.lock:
            for gw in self.gateways.values():
                try:
                    gw.write_status(force=True)
                finally:
                    gw.close()
            self.gateways.clear()


def from_config(ecfg, outbox, packages, *, project_root: Path, symbols: dict | None = None, token_ok: bool = True,
                now=time.time) -> EdgeGateway:
    return EdgeGateway(ecfg.root, outbox, packages, routing_file=Path(project_root) / "config" / "live_routing.yaml",
                       rules_dir=Path(project_root) / "config" / "broker_rules",
                       send_enabled=ecfg.gateway_send_enabled and token_ok, workstation=ecfg.workstation,
                       symbols=symbols, now=now, summary_every_s=ecfg.gateway_summary_every_s)


__all__ = ["EdgeGateway", "EVENT_KIND", "SUMMARY_KIND", "KINDS", "from_config"]

