"""接收端的 HTTP 服務（python -m fx bridge）。獨立進程，不和控制台同一個端口。

安全
- 默認只綁 127.0.0.1。要讓局域網裡的 Windows 連進來，必須在 config/settings.yaml 的 bridge.bind 顯式寫
  本機的局域網 IP；不接受 0.0.0.0 / :: 這種「全部網卡」，也不接受主機名。這個地址還在本機網卡上就用它，
  不在時改用默認路由的當前 IPv4，仍然只綁這一個地址。
- 綁非回環地址時必須配置共享令牌（≥ 16 字），否則拒絕啟動。令牌從環境變量 FX_BRIDGE_TOKEN、
  bridge.token_file 指定的文件、或項目根 .env 的 FX_BRIDGE_TOKEN= 讀（都不入庫），用常數時間比較。
- 可選來源 IP 允許列表（bridge.allow_ips，IP 或網段）；列表非空時只收列表裡的地址（本機回環照收）。
- 只處理三個 POST 路徑，其餘 404；請求體大小上限、必須 application/json、帶 Origin 頭（瀏覽器）的一律拒絕。
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import math
import os
import signal
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import livestore, protocol
from .receiver import BridgeConfig, Receiver

MIN_TOKEN_LEN = 16
# 工作站寄件匣補送時帶的原始接收時刻（UTC ISO）與工作站代號。只在回環來源＋令牌正確時採用；見 _received_at / _edge_host。
RECEIVED_AT_HEADER = "X-FX-Edge-Received-At"
EDGE_HOST_HEADER = "X-FX-Edge-Host"
RECEIVED_AT_MAX_AHEAD_S = 5
RESERVED_PORTS = {8770: "留給別的服務", 8801: "分析平台默認端口"}


class ConfigError(Exception):
    pass


def load_token(bst: dict, root: Path, env_path: Path | None = None) -> str | None:
    """共享令牌：環境變量 FX_BRIDGE_TOKEN > bridge.token_file > 項目根 .env 的 FX_BRIDGE_TOKEN。
    只取這一個鍵，不打印、不記錄。"""
    tok = os.environ.get("FX_BRIDGE_TOKEN")
    if tok:
        return tok.strip()
    tf = (bst or {}).get("token_file")
    if tf:
        p = Path(tf)
        p = p if p.is_absolute() else root / p
        if not p.is_file():
            raise ConfigError(f"bridge.token_file 指定的文件不存在：{p}")
        return p.read_text(encoding="utf-8").strip() or None
    env = env_path if env_path is not None else root / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "FX_BRIDGE_TOKEN":
                return v.strip().strip('"').strip("'") or None
    return None


def check_config(bind: str, port: int, token: str | None, allow_ips) -> list[str]:
    """啟動前檢查；返回錯誤列表（空 = 可以啟動）。只看值，不真的綁定。"""
    errs = []
    try:
        ip = ipaddress.ip_address(str(bind))
    except ValueError:
        return [f"bridge.bind 必須是 IP 地址（例如 127.0.0.1 或本機的局域網 IP），收到 {bind!r}"]
    if ip.is_unspecified:
        errs.append(f"bridge.bind 不許用 {bind}（會在所有網卡上開放）；請寫本機的局域網 IP，例如 192.168.1.20")
    if not ip.is_loopback and (ip.is_multicast or ip.is_reserved):
        errs.append(f"bridge.bind 必須是可用的單播 IP 地址，收到 {bind!r}")
    if not ip.is_loopback:
        if not token:
            errs.append("綁定非回環地址時必須配置共享令牌（環境變量 FX_BRIDGE_TOKEN、bridge.token_file 或 .env 的 FX_BRIDGE_TOKEN）")
        elif len(token) < MIN_TOKEN_LEN:
            errs.append(f"共享令牌太短（至少 {MIN_TOKEN_LEN} 個字符）")
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        errs.append(f"bridge.port 應在 1024–65535，收到 {port!r}")
    elif port in RESERVED_PORTS:
        errs.append(f"端口 {port} {RESERVED_PORTS[port]}，請換一個")
    for x in allow_ips or []:
        try:
            ipaddress.ip_network(str(x), strict=False)
        except ValueError:
            errs.append(f"bridge.allow_ips 裡 {x!r} 不是 IP 或網段")
    return errs


def ip_allowed(ip: str, allow_ips) -> bool:
    if not allow_ips:
        return True
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if a.is_loopback:
        return True
    return any(a in ipaddress.ip_network(str(n), strict=False) for n in allow_ips)


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, addr, receiver: Receiver, cfg: BridgeConfig):
        self.receiver = receiver
        self.cfg = cfg
        self._stop = threading.Event()
        super().__init__(addr, Handler)

    def start_periodic(self, every: float = 5.0):
        def loop():
            while not self._stop.wait(every):
                try:
                    self.receiver.periodic()
                except Exception as e:          # noqa: BLE001 - 後台線程不許死
                    sys.stderr.write(f"接收端後台工作出錯：{type(e).__name__}: {e}\n")
        t = threading.Thread(target=loop, name="bridge-periodic", daemon=True)
        t.start()
        return t

    def stop(self):
        self._stop.set()


class Handler(BaseHTTPRequestHandler):
    server: BridgeServer
    protocol_version = "HTTP/1.1"
    timeout = 15
    PATHS = protocol.PATHS              # 子類（fx.edge.server）可擴充路徑表
    ALLOW_RECEIVED_AT = True            # 子類可關掉時間覆寫（工作站本機收 EA 不接受）

    def log_message(self, fmt, *args):         # 拒收另有記錄，終端不刷屏
        pass

    def _send(self, status: int, obj: dict):
        # 緊湊格式（沒有空格）：EA 用字符串查找讀 "need":{…}
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _deny(self, status: int, reason: str, *, record: bool = True):
        if record:
            self.server.receiver.reject(reason, ip=self.client_address[0], path=self.path[:80])
        self.close_connection = True
        try:
            self._send(status, {"ok": False, "error": reason})
        except OSError:
            pass

    def do_GET(self):
        self._deny(404, "沒有這個路徑", record=False)

    do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_GET

    def _local_workstation_quotes(self) -> bool:
        """主控接收器一律沿用已配置的令牌，包括由本機轉發的請求。"""
        return False

    def do_POST(self):
        cfg = self.server.cfg
        ip = self.client_address[0]
        try:
            if not ip_allowed(ip, cfg.allow_ips):
                return self._deny(403, f"來源地址 {ip} 不在允許列表")
            if self.path not in self.PATHS:
                return self._deny(404, "沒有這個路徑", record=False)
            if self.headers.get("Origin"):
                return self._deny(403, "不接受瀏覽器發來的請求")
            if self.headers.get("Transfer-Encoding"):
                return self._deny(411, "不支持分塊傳輸，請帶 Content-Length")
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._deny(415, "Content-Type 必須是 application/json")
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n < 0:
                return self._deny(411, "缺 Content-Length")
            if n == 0 or n > cfg.max_body_kb * 1024:
                return self._deny(413, f"請求體為空或超過 {cfg.max_body_kb} KB")
            if cfg.token and not self._local_workstation_quotes():
                got = (self.headers.get(protocol.TOKEN_HEADER) or "").encode("utf-8")
                if not hmac.compare_digest(got, cfg.token.encode("utf-8")):
                    return self._deny(401, "令牌不對")
            now_override = None
            if self.headers.get(RECEIVED_AT_HEADER) is not None:
                now_override, why = self._received_at(ip)
                if why:
                    return self._deny(400, why)
            edge_host = None
            if self.headers.get(EDGE_HOST_HEADER) is not None:
                edge_host, why = self._edge_host(ip)
                if why:
                    return self._deny(400, why)
            body = self.rfile.read(n)
            if len(body) != n:
                return self._deny(400, "請求體不完整")
            status, out = self._dispatch(body, ip, now_override, edge_host=edge_host)
            self._send(status, out)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:                  # noqa: BLE001 - 對外只給一句話
            sys.stderr.write(f"接收端內部錯誤：{type(e).__name__}: {e}\n")
            try:
                self._send(500, {"ok": False, "error": "接收端內部錯誤"})
            except OSError:
                pass


    def _override_guard(self, ip: str, label: str) -> str | None:
        """回環＋共享令牌守衛：拒絕外部或未認證請求覆寫橋接元資料。"""
        if not self.ALLOW_RECEIVED_AT:
            return f"這個服務不接受{label}"
        try:
            loop = ipaddress.ip_address(ip).is_loopback
        except ValueError:
            loop = False
        if not loop:
            return f"{label}只接受本機回環來源"
        if not self.server.cfg.token:
            return f"{label}需要配置共享令牌"
        return None

    def _received_at(self, ip: str) -> tuple[float | None, str | None]:
        """X-FX-Edge-Received-At 的三條守衛：來源是回環、配置了令牌且已核對正確（走到這裡令牌已過）、
        值是帶時區的 ISO 且不晚於本機時鐘 + 5 秒。任一條不過 ⟹ (None, 拒收原因)。"""
        why = self._override_guard(ip, "接收時刻覆寫")
        if why:
            return None, why
        raw = self.headers.get(RECEIVED_AT_HEADER) or ""
        try:
            d = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if d.tzinfo is None:
                raise ValueError
            t = d.timestamp()
        except (ValueError, OverflowError):
            return None, "接收時刻覆寫的格式不對（要帶時區的 ISO 時刻）"
        if not math.isfinite(t) or t > self.server.receiver.now() + RECEIVED_AT_MAX_AHEAD_S:
            return None, "接收時刻覆寫晚於本機時鐘"
        return t, None

    def _edge_host(self, ip: str) -> tuple[str | None, str | None]:
        """X-FX-Edge-Host 的守衛：服務允許、回環來源、已配置並驗證令牌，且值符合工作站代號格式。"""
        why = self._override_guard(ip, "工作站來源覆寫")
        if why:
            return None, why
        vals = self.headers.get_all(EDGE_HOST_HEADER) or []
        if len(vals) != 1:
            return None, "工作站來源覆寫格式不合法"
        raw = vals[0].strip()
        try:
            return livestore.workstation_id(raw), None
        except ValueError:
            return None, "工作站來源覆寫格式不合法"

    def _dispatch(self, body: bytes, ip: str, now_override: float | None,
                  edge_host: str | None = None) -> tuple[int, dict]:
        kw = {}
        if now_override is not None:
            kw["now_override"] = now_override
        if edge_host is not None:
            kw["workstation"] = edge_host
        return self.server.receiver.handle(self.path, body, ip, **kw)


def bind_loopback(srv: BridgeServer) -> BridgeServer | None:
    """主地址不是回環時，同一端口再聽 127.0.0.1，給本機 SSH 轉接用。回環來源本來就允許。"""
    host, port = srv.server_address[0], srv.server_address[1]
    try:
        if ipaddress.ip_address(host).is_loopback:
            return None
    except ValueError:
        return None
    try:
        extra = BridgeServer(("127.0.0.1", port), srv.receiver, srv.cfg)
    except OSError as exc:
        raise ConfigError(f"本機回環 {port} 未能加聽：{exc}") from exc
    try:
        threading.Thread(target=extra.serve_forever, kwargs={"poll_interval": 0.5}, name="bridge-loopback", daemon=True).start()
    except Exception as exc:
        extra.server_close()
        raise ConfigError(f"本機回環監聽線程啟動失敗：{type(exc).__name__}: {exc}") from exc
    return extra


def make(cfg: BridgeConfig, symbols: dict, live_dir: Path, state_path: Path, *, hist_data_dir=None,
         port: int | None = None, now=None, workstation: str | None = None) -> BridgeServer:
    """建服務（不檢查配置；serve() 會先 check_config）。測試用 127.0.0.1 + port=0。"""
    kw = {} if now is None else {"now": now}
    if workstation is not None:
        kw["workstation"] = workstation
    rec = Receiver(cfg, symbols, live_dir, state_path, hist_data_dir=hist_data_dir, **kw)
    try:
        srv = BridgeServer((cfg.bind, cfg.port if port is None else port), rec, cfg)
    except Exception:
        rec.close()
        raise
    rec.state["listen"] = f"http://{cfg.bind}:{srv.server_address[1]}"
    rec.write_state(force=True)
    return srv


def paths_from_settings(st: dict, root: Path) -> tuple[Path, Path]:
    b = st.get("bridge") or {}
    live = Path(os.environ.get("FX_LIVE_DIR") or b.get("live_dir") or "data/live")
    state = Path(os.environ.get("FX_BRIDGE_STATE") or b.get("state_file") or ".cache/bridge/status.json")
    return (live if live.is_absolute() else root / live), (state if state.is_absolute() else root / state)


def serve(*, bind: str | None = None, port: int | None = None) -> None:
    from ..data import config
    st = config.settings()
    bst = dict(st.get("bridge") or {})
    if bind:
        bst["bind"] = bind
    if port:
        bst["port"] = port
    try:
        from .bindaddr import apply_bind
        note = apply_bind(bst)
        token = load_token(bst, config.ROOT)
    except ConfigError as e:
        sys.exit(f"接收端沒有啟動：{e}")
    cfg = BridgeConfig.from_settings(bst, token=token)
    errs = check_config(cfg.bind, cfg.port, token, cfg.allow_ips)
    if errs:
        sys.exit("接收端沒有啟動：\n" + "\n".join(f"  - {e}" for e in errs))
    if not cfg.symbol_map:
        sys.exit("接收端沒有啟動：config/settings.yaml 的 bridge.symbol_map 是空的（券商品種名 → 系統品種名）")
    live_dir, state_path = paths_from_settings(st, config.ROOT)
    srv = make(cfg, config.symbols(), live_dir, state_path, hist_data_dir=config.data_dir())
    def _term(*_):
        raise KeyboardInterrupt
    extra = None
    try:
        extra = bind_loopback(srv)
        srv.start_periodic()
        signal.signal(signal.SIGTERM, _term)
        print(f"MT4 接收端已啟動：{srv.receiver.state['listen']}（令牌：{'已配置' if token else '未配置，只限本機'}）"
              f"；數據寫到 {live_dir}" + (f"；{note}" if note else "") + "；Ctrl+C 停止", flush=True)
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        if extra is not None:
            extra.shutdown()
            extra.server_close()
        srv.stop()
        srv.server_close()
        srv.receiver.close()
        print("接收端已停止。", flush=True)
