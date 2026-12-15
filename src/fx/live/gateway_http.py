"""下單網關的 HTTP 服務（fx live gateway run / probe）。獨立進程、獨立端口（預設 127.0.0.1:8791）。

拓撲：下單 EA 的 WebRequest → Windows 本機 http80_relay（127.0.0.1:80，與只讀 EA 同一條 SSH 轉接 relay-demo）
→ Mac 的 sshrelay 把 /bridge/v2/* 交給 127.0.0.1:8791（v1 三個路徑照舊交給 8790 的行情接收端）。
網關與行情接收端分成兩個進程：停網關不影響行情與影子；行情接收端的代碼與行為不變。

安全與 v1 接收端相同（沿用 fx.bridge.httpd 的檢查）：預設只綁回環；非回環必須配置令牌；令牌常數時間比較；
不收帶 Origin 的瀏覽器請求；必須 application/json 與 Content-Length；只處理三個 v2 POST 路徑，GET / 回 200 供健康檢查。
"""
from __future__ import annotations

import fcntl
import hmac
import json
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..bridge import protocol_v2 as P2
from ..bridge.httpd import ConfigError, check_config, load_token
from .gateway import Gateway
from .routing import GatewayConfig

MAX_BODY = 512 * 1024


class GatewayLocked(RuntimeError):
    pass


def acquire_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    f = open(directory / ".gateway.lock", "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise GatewayLocked(f"已有另一個網關（或探測）在用 {directory}：全帳戶只許一個寫者") from None
    return f


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, addr, gateway: Gateway, token: str | None):
        self.gateway = gateway
        self.token = token
        self._stop = threading.Event()
        super().__init__(addr, Handler)

    def start_periodic(self, every: float = 1.0):
        def loop():
            while not self._stop.wait(every):
                try:
                    self.gateway.tick()
                except Exception as e:  # noqa: BLE001 - 後台線程不許死
                    sys.stderr.write(f"網關週期工作出錯：{type(e).__name__}: {e}\n")
        t = threading.Thread(target=loop, name="gateway-periodic", daemon=True)
        t.start()
        return t

    def stop(self):
        self._stop.set()


class Handler(BaseHTTPRequestHandler):
    server: GatewayServer
    protocol_version = "HTTP/1.1"
    timeout = 15

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            return self._send(200, {"ok": True, "service": "fx-order-gateway"})
        self.close_connection = True
        self._send(404, {"ok": False, "error": "沒有這個路徑"})

    def do_PUT(self):
        self.close_connection = True
        self._send(404, {"ok": False, "error": "沒有這個路徑"})

    do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_PUT

    def do_POST(self):
        try:
            if self.path not in P2.PATHS:
                return self._deny(404, "沒有這個路徑")
            if self.headers.get("Origin"):
                return self._deny(403, "不接受瀏覽器發來的請求")
            if self.headers.get("Transfer-Encoding"):
                return self._deny(411, "不支持分塊傳輸")
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._deny(415, "Content-Type 必須是 application/json")
            try:
                n = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                n = -1
            if n <= 0 or n > MAX_BODY:
                return self._deny(413 if n > MAX_BODY else 411, "缺 Content-Length 或請求體過大")
            if self.server.token:
                got = (self.headers.get(P2.TOKEN_HEADER) or "").encode("utf-8")
                if not hmac.compare_digest(got, self.server.token.encode("utf-8")):
                    return self._deny(401, "令牌不對")
            body = self.rfile.read(n)
            if len(body) != n:
                return self._deny(400, "請求體不完整")
            status, out = self.server.gateway.handle(self.path, body)
            self._send(status, out)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"網關內部錯誤：{type(e).__name__}: {e}\n")
            try:
                self._send(500, {"ok": False, "error": "網關內部錯誤"})
            except OSError:
                pass

    def _deny(self, status, reason):
        self.close_connection = True
        try:
            self._send(status, {"ok": False, "error": reason})
        except OSError:
            pass


def make(cfg: GatewayConfig, *, token: str | None = None, port: int | None = None, now=time.time,
         probe: bool = False) -> GatewayServer:
    """建服務（測試用 127.0.0.1 + port=0）。不檢查設定、不取鎖；serve() 才做。"""
    gw = Gateway(cfg, now=now, probe=probe)
    try:
        return GatewayServer((cfg.bind, cfg.port if port is None else port), gw, token)
    except Exception:
        gw.close()
        raise


def serve(*, probe: bool = False, out: Path | None = None) -> int:
    from ..data import config
    from . import routing
    st = config.settings()
    cfg = routing.load(st)
    routing.require_mac_owner(st, cfg.account.server)  # run、probe 都必須在取鎖、綁埠前檢查
    try:
        token = load_token(st.get("bridge") or {}, config.ROOT)
    except ConfigError as e:
        sys.exit(f"網關沒有啟動：{e}")
    errs = check_config(cfg.bind, cfg.port, token, [])
    if cfg.send_enabled and not token:
        errs.append("總開關已開但沒有共享令牌：拒絕啟動")
    if errs:
        sys.exit("網關沒有啟動：\n" + "\n".join(f"  - {e}" for e in errs))
    lock = acquire_lock(cfg.directory)
    srv = make(cfg, token=token, probe=probe)
    if probe:
        from .probe import ProbeRunner
        srv.gateway.probe = ProbeRunner(srv.gateway, out=out)

    def _term(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)
    srv.start_periodic()
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    t.start()
    mode = "探測模式" if probe else ("可送單（仍受閘門）" if cfg.send_enabled else "只算不送（總開關關）")
    print(f"下單網關已啟動：http://{cfg.bind}:{srv.server_address[1]}（{mode}）；帳本 {cfg.directory}", flush=True)
    rc = 0
    try:
        while t.is_alive():
            t.join(0.5)
            if probe and srv.gateway.probe.finished:
                print(json.dumps(srv.gateway.probe.summary(), ensure_ascii=False, indent=1), flush=True)
                rc = 0 if srv.gateway.probe.result_mode == "hedging" else 2
                break
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        srv.shutdown()
        srv.server_close()
        srv.gateway.write_status(force=True)
        srv.gateway.close()
        lock.close()
        print("下單網關已停止。", flush=True)
    return rc
