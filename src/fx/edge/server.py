"""工作站本機收行情（MT4 → 127.0.0.1:80）＋ 狀態埠（127.0.0.1:8795 GET /edge/v1/status）。

收行情沿用 bridge.httpd.Handler 的來源、路徑、Origin、分塊、Content-Type 及長度檢查。
- 已配置設備代號的本機行情入口不要求令牌。主控回傳及 v2 交易保留原有驗證。
- 路徑表多了 v2 三條（檢查照樣先過）：E4 本機下單網關（edge.gateway.enabled）開著 ⟹ 交給執行器內的網關
  （fx.edge.gateway_host，按 MT4 當下登入的帳戶分帳）；關著或沒起來 ⟹ 回 503「本機下單尚未啟用」。
  v2 請求不進寄件匣（網關自己把事件與帳戶摘要送回總台）。
- 分派：交給工作站本機的 Receiver（回補協商在本機完成，回應原樣回給 EA）；回 200 的請求
  在同一把 Receiver 鎖裡追加進寄件匣（順序與本機處理順序一致），追加成功才把 200 回給 EA。
  追加失敗 ⟹ 回 503 讓 EA 重送（本機 Receiver 的落盤按時間去重，重送無害）。
不接受 X-FX-Edge-Received-At（那是 Mac 接收端給補送用的）。
"""
from __future__ import annotations

import ipaddress
import json
import os
import shutil
import sys
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..bridge import collection, protocol, protocol_v2
from ..bridge.httpd import BridgeServer, Handler
from ..bridge.livestore import source_id
from ..bridge.receiver import BridgeConfig, Receiver
from . import EDGE_VERSION
from .outbox import Outbox, OutboxError, iso, parse_iso

V2_DISABLED = {"ok": False, "error": "本機下單尚未啟用"}
STATUS_PATH = "/edge/v1/status"
STATUS_SCHEMA = 1


class EdgeHandler(Handler):
    PATHS = {**protocol.PATHS, **protocol_v2.PATHS}
    ALLOW_RECEIVED_AT = False
    server: "EdgeServer"

    def _local_workstation_quotes(self) -> bool:
        """只接受本機直接連入的三條行情路徑，其他端點預設沿用驗證。"""
        if not self.server.receiver.workstation or self.path not in (
                "/bridge/v1/hello", "/bridge/v1/heartbeat", "/bridge/v1/bars"):
            return False
        if any(h in self.headers for h in ("Origin", "Forwarded", "X-Forwarded-For",
                                          "X-Forwarded-Host", "X-Real-IP", "Via")):
            return False
        bound, port = self.server.server_address[:2]
        if not (ipaddress.ip_address(bound).is_loopback and ipaddress.ip_address(self.client_address[0]).is_loopback):
            return False
        hosts = self.headers.get_all("Host", [])
        addr = f"[{bound}]" if ":" in bound else bound
        return len(hosts) == 1 and hosts[0].lower() in (addr, f"{addr}:{port}", "localhost", f"localhost:{port}")

    def _dispatch(self, body: bytes, ip: str, now_override, edge_host: str | None = None):
        if self.path in protocol_v2.PATHS:
            gw = self.server.gateway
            if gw is None:
                return 503, dict(V2_DISABLED)
            status, out = gw.handle(self.path, body)
            self.server.last_order_ea_at = gw.now()
            return status, out
        rec = self.server.receiver
        with rec.lock:
            at = rec.now()
            status, out = rec.handle(self.path, body, ip)
            if status == 200:
                try:
                    self.server.outbox.append(protocol.PATHS[self.path], self.path, body, at)
                except (OutboxError, OSError) as e:
                    self.server.outbox_errors += 1
                    self.server.last_outbox_error = f"{type(e).__name__}: {e}"
                    sys.stderr.write(f"寄件匣追加失敗：{e}\n")
                    return 503, {"ok": False, "error": "寄件匣寫入失敗，請稍後重送"}
            self.server.last_ea_at = at
            return status, out


def _exclusive_bind(server) -> None:
    """Windows 的 SO_REUSEADDR 允許兩個程序同時監聽同一埠（12-13 實戰：舊 SSH 轉接與執行器同時聽 80，
    EA 請求被隨機分走）。Windows 上改用 SO_EXCLUSIVEADDRUSE，埠被佔就綁不上（退出碼 5）。"""
    if os.name == "nt":
        server.socket.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)


class EdgeServer(BridgeServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        _exclusive_bind(self)
        super().server_bind()

    def __init__(self, addr, receiver: Receiver, cfg: BridgeConfig, outbox: Outbox):
        self.outbox = outbox
        self.outbox_errors = 0
        self.last_outbox_error: str | None = None
        self.last_ea_at: float | None = None
        self.gateway = None                   # E4：執行器把 fx.edge.gateway_host.EdgeGateway 掛上來
        self.last_order_ea_at: float | None = None
        ThreadingHTTPServer.__init__(self, addr, EdgeHandler)
        self.receiver = receiver
        self.cfg = cfg
        self._stop = threading.Event()


def _check_loopback(bind: str):
    if not ipaddress.ip_address(bind).is_loopback:
        raise ValueError(f"只許綁回環地址，收到 {bind!r}")


def make_edge_server(bcfg: BridgeConfig, symbols: dict, live_dir: Path, state_path: Path, outbox: Outbox, *,
                     bind: str = "127.0.0.1", port: int = 80, now=None, hist_data_dir=None,
                     workstation: str | None = None) -> EdgeServer:
    _check_loopback(bind)
    kw = {} if now is None else {"now": now}
    if workstation is not None:
        kw["workstation"] = workstation
    rec = Receiver(bcfg, symbols, live_dir, state_path, hist_data_dir=hist_data_dir, **kw)
    rec.operator_reconcile = False        # Mac 端功能，依賴 fcntl（12-13 實戰：工作站每次心跳都 500）
    try:
        srv = EdgeServer((bind, port), rec, bcfg, outbox)
    except Exception:
        rec.close()
        raise
    rec.state["listen"] = f"http://{bind}:{srv.server_address[1]}"
    rec.write_state(force=True)
    return srv


# ── 狀態 ─────────────────────────────────────────────────
_CODE_SHA: str | None = None


def code_sha() -> str:
    """fx 套件全部 .py 的內容雜湊（前 12 位）：工作站上沒有 git，用它核對部署的是哪一版。"""
    global _CODE_SHA
    if _CODE_SHA is None:
        import hashlib
        pkg = Path(__file__).resolve().parents[1]
        h = hashlib.sha256()
        for p in sorted(pkg.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            h.update(p.relative_to(pkg).as_posix().encode("utf-8") + b"\0")
            h.update(p.read_bytes() + b"\0")
        _CODE_SHA = h.hexdigest()[:12]
    return _CODE_SHA


def _source_age(source: dict, now: float, field: str = "last_seen") -> float | None:
    try:
        return now - parse_iso(source[field]) if source.get(field) else None
    except (ValueError, OverflowError, OSError):
        return None


def _superseded(sid: str, source: dict, workstation: str | None, sources: dict,
                ages: dict, stale: int) -> bool:
    """只隱藏本機同一終端已接替的過期券商鍵。換登入後仍可用實際切換紀錄核對。"""
    server, instance = source.get("server"), source.get("instance")
    if not workstation or source.get("workstation") or not isinstance(server, str) or not server:
        return False
    if sid != source_id(server, instance) or ages[sid] is None or ages[sid] <= stale:
        return False
    current_id = source_id(workstation, instance)
    current = sources.get(current_id)
    age = ages.get(current_id)
    if not current or age is None or not 0 <= age <= stale:
        return False
    if current.get("workstation", workstation) != workstation or current.get("instance") != instance:
        return False
    if current.get("server") == server or any(
        isinstance(change, dict) and change.get("from_server") == server
        for change in current.get("server_switches") or []):
        return True
    # 舊版在同機切換伺服器時寫了兩個來源，直到升級後才開始記 server_switches。
    # 只承認本機同一終端、前後心跳可銜接，且後一來源已由設備接替的歷史紀錄。
    active_server = current.get("server")
    if not active_server or current.get("connected") is not True:
        return False
    successor_id = source_id(active_server, instance)
    successor = sources.get(successor_id) or {}
    if (successor.get("server") != active_server or successor.get("workstation")
            or successor.get("instance") != instance or ages.get(successor_id) is None
            or ages[successor_id] <= stale):
        return False
    if not source.get("symbols"):
        return False
    for key in ("first_seen", "last_hello"):
        try:
            at = parse_iso(successor.get(key))
            if at <= parse_iso(successor["last_seen"]) and 0 < at - parse_iso(source["last_seen"]) <= stale:
                break
        except (ValueError, OverflowError, OSError):
            continue
    else:
        return False
    for symbol, row in source["symbols"].items():
        if symbol not in (current.get("symbols") or {}) or any(
                gap.get("status") == "open" for gap in (row.get("gaps") or {}).values()):
            return False
    return True


def _sources(rec: Receiver, now: float, stale: int) -> tuple[list[dict], list[str], dict]:
    out, overdue = [], []
    with rec.lock:
        smap, _, wanted, rev = rec._active_collection()
        # 清單和實收取自同一次快照。缺項由面板標示，不能填成收到過的報價。
        plan = {"workstation": rec.workstation, "symbols_rev": rev,
                "collection_symbols": [smap[name] for name in wanted]} if rec.workstation else {}
        sources = rec.state.get("sources") or {}
        ages = {sid: _source_age(s, now) for sid, s in sources.items()}
        # 本機預設終端整體失聯時，舊登入紀錄仍留在 sources 供排查，只發一則設備告警。
        # 如仍有新鮮回報，按上面的接替證據逐筆判定，不掩蓋另一個尚未釐清的來源。
        default_offline = rec.workstation and not any(
            s.get("instance") is None and ages[key] is not None and 0 <= ages[key] <= stale
            for key, s in sources.items())
        for sid, s in sorted(sources.items()):
            if _superseded(sid, s, rec.workstation, sources, ages, stale):
                continue
            if ages[sid] is None or ages[sid] > stale:
                alarm = sid
                if (default_offline and ages[sid] is not None and not s.get("workstation")
                        and s.get("instance") is None and isinstance(s.get("server"), str)
                        and s["server"] and sid == source_id(s["server"])):
                    alarm = source_id(rec.workstation)
                if alarm not in overdue:
                    overdue.append(alarm)
            syms = []
            rows = collection.reported_symbol_rows(s, smap if rec.workstation or "reported_symbols" in s else None)
            for sym, ss in sorted(rows.items()):
                gaps = ss.get("gaps") or {}
                syms.append({"symbol": sym, "last_bar": ss.get("last_bar"),
                             "gaps_open": sum(1 for g in gaps.values() if g.get("status") == "open")})
            item = {"source": sid, "server": s.get("server"), "last_seen": s.get("last_seen"),
                    "last_bars": s.get("last_bars"), "symbols": syms}
            if rec.workstation:
                reported = _source_age(s, now, "symbols_reported_at")
                item["report_fresh"] = (s.get("workstation") == rec.workstation
                                        and reported is not None and 0 <= reported <= stale)
                item["connected"] = s.get("connected")
            out.append(item)
    return out, overdue, plan


def build_status(*, started_at: float, now: float, listen: dict, rec: Receiver, outbox: Outbox,
                 disk_root: Path, edge_srv: EdgeServer | None = None, disk_warn_mib: int = 1024,
                 controller_warn_s: int = 900, extra_warnings: list[str] | None = None) -> dict:
    """面板讀的狀態 JSON（格式固定；不得含令牌等秘密）。"""
    ob = outbox.stats()
    ack = outbox.acked()
    try:
        free = shutil.disk_usage(disk_root).free // (1024 * 1024)
    except OSError:
        free = 0
    stale = 3 * int(rec.cfg.heartbeat_s)
    sources, offline, plan = _sources(rec, now, stale)
    warns = list(extra_warnings or [])
    if outbox.broken:
        warns.append(f"寄件匣雜湊鏈損壞，已停止追加：{outbox.broken}")
    overdue = outbox.overdue_unacked()
    if overdue:
        warns.append(f"有 {len(overdue)} 個超過保留天數的寄件匣分段尚未被 Mac 確認，暫不刪除（最舊 {overdue[0]}）")
    if edge_srv is not None and edge_srv.last_outbox_error:
        warns.append(f"寄件匣寫入失敗過 {edge_srv.outbox_errors} 次（最近：{edge_srv.last_outbox_error}）")
    if disk_warn_mib and free < disk_warn_mib:
        warns.append(f"磁碟剩餘空間不足 {disk_warn_mib} MiB（剩 {free} MiB）")
    if not sources:
        warns.append("尚未收到 MT4 的任何行情（EA 沒連上本機）")
    for sid in offline:
        warns.append(f"來源 {sid} 超過 {stale} 秒沒有聯繫")
    lc = ack.get("last_contact")
    if lc is None:
        if ob["last_seq"]:
            warns.append("Mac 尚未拉取過寄件匣")
    else:
        try:
            if now - parse_iso(lc) > controller_warn_s:
                warns.append(f"Mac 已超過 {controller_warn_s // 60} 分鐘沒有拉取（寄件匣照常累積）")
        except ValueError:
            pass
    return {"schema": STATUS_SCHEMA, "version": EDGE_VERSION, "code_sha": code_sha(), "pid": os.getpid(),
            **plan,
            "started_at": iso(started_at), "now": iso(now), "listen": dict(listen),
            "sources": sources, "outbox": ob,
            "controller": {"acked_seq": ack["acked_seq"], "last_contact": lc},
            "disk_free_mib": int(free), "warnings": warns}


class StatusServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        _exclusive_bind(self)
        super().server_bind()

    daemon_threads = True
    request_queue_size = 8

    def __init__(self, addr, provider):
        _check_loopback(addr[0])
        self.provider = provider
        super().__init__(addr, StatusHandler)


class StatusHandler(BaseHTTPRequestHandler):
    server: StatusServer
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, fmt, *args):
        pass

    def _send(self, status: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != STATUS_PATH or self.headers.get("Origin"):
            self.close_connection = True
            return self._send(404, {"ok": False, "error": "沒有這個路徑"})
        try:
            self._send(200, self.server.provider())
        except Exception as e:                  # noqa: BLE001
            sys.stderr.write(f"狀態產生失敗：{type(e).__name__}: {e}\n")
            self._send(500, {"ok": False, "error": "狀態產生失敗"})

    def do_POST(self):
        self.close_connection = True
        self._send(405, {"ok": False, "error": "只接受 GET"})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_POST
