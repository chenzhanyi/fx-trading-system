"""分析平台的 HTTP 服務：標準庫 ThreadingHTTPServer，只綁 127.0.0.1。"""
from __future__ import annotations

import gzip
import json
import re
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import api
from .api import ApiError, App
from .jobs import JobManager

HOST = "127.0.0.1"
DEFAULT_PORT = 8801
STATIC_DIR = Path(__file__).resolve().parent / "static"
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
        ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8", ".json": "application/json"}
RUN_RE = r"([A-Za-z0-9][A-Za-z0-9_.-]{0,127})"


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, app: App, jobs: JobManager):
        self.app = app
        self.jobs = jobs
        super().__init__((HOST, port), Handler)


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):            # 只記錯誤，免得終端被刷屏
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ── 輸出 ─────────────────────────────────────────────
    def _send(self, status: int, body: bytes, ctype: str, *, cache: bool = False):
        if len(body) > 32_768 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, compresslevel=5)
            enc = True
        else:
            enc = False
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if enc:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj):
        body = json.dumps(api.clean(obj), ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        """擋 DNS 重綁定：Host 必須是本機名。"""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in ("127.0.0.1", "localhost")

    # ── 路由 ─────────────────────────────────────────────
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str):
        try:
            if not self._host_ok():
                raise ApiError(403, "只接受本機訪問")
            u = urlsplit(self.path)
            path = unquote(u.path)
            q = {k: v[-1] for k, v in parse_qs(u.query).items()}
            if not path.startswith("/api/"):
                if method != "GET":
                    raise ApiError(405, "不支持的請求")
                return self._static(path)
            status, obj = self._api(method, path, q)
            self._json(status, obj)
        except ApiError as e:
            self._json(e.status, {"error": e.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:                    # noqa: BLE001 - 對外只給一句話，細節進終端
            sys.stderr.write(f"服務內部錯誤：{type(e).__name__}: {e}\n")
            try:
                self._json(500, {"error": "服務內部錯誤，請看啟動平台的終端輸出"})
            except OSError:
                pass

    def _api(self, method: str, path: str, q: dict):
        app, jobs = self.server.app, self.server.jobs
        if method == "GET":
            if path == "/api/meta":
                return api.meta(app)
            if path == "/api/runs":
                return api.list_runs(app)
            m = re.fullmatch(r"/api/runs/" + RUN_RE + r"(/trades|/rejects|/orders)?", path)
            if m:
                fn = {None: api.run_detail, "/trades": api.run_trades, "/rejects": api.run_rejects,
                      "/orders": api.run_orders}[m.group(2)]
                return fn(app, m.group(1))
            if path.startswith("/api/runs/"):
                raise ApiError(400, "回測編號格式不對")
            if path == "/api/bars":
                return api.bars(app, q)
            if path == "/api/jobs":
                return 200, {"jobs": jobs.list()}
            m = re.fullmatch(r"/api/jobs/([0-9a-f]{8})", path)
            if m:
                return 200, jobs.get(m.group(1))
            raise ApiError(404, "沒有這個接口")
        if method == "POST" and path == "/api/jobs":
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
            if ctype != "application/json":           # 逼跨站請求走預檢，而我們不回應預檢
                raise ApiError(415, "請求格式不對")
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 65_536:
                raise ApiError(400, "請求內容為空或過大")
            try:
                form = json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ApiError(400, "請求內容不是有效的 JSON") from None
            return 202, jobs.submit(form)
        raise ApiError(405, "不支持的請求")

    def _static(self, path: str):
        if path in ("/", "/index.html"):
            rel = "index.html"
        elif path.startswith("/static/"):
            rel = path[len("/static/"):]
        else:
            raise ApiError(404, "找不到頁面")
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", rel) or ".." in rel:
            raise ApiError(404, "找不到頁面")
        f = (STATIC_DIR / rel).resolve()
        if STATIC_DIR not in f.parents or not f.is_file() or f.suffix not in MIME:
            raise ApiError(404, "找不到頁面")
        self._send(200, f.read_bytes(), MIME[f.suffix], cache="/vendor/" in f.as_posix())


def make_server(port: int = DEFAULT_PORT, *, runs_dir=None, data_dir=None, segments=None,
                symbols=None, registry=None, runner=None, env=None) -> Server:
    from ..data import config
    from ..strategies import LOAD_ERRORS, REGISTRY

    st = config.settings() if segments is None else None
    app = App(runs_dir=runs_dir or config.path("runs_dir"), data_dir=data_dir or config.data_dir(),
              segments=segments if segments is not None else st["segments"],
              symbols=symbols if symbols is not None else config.symbols(),
              registry=registry if registry is not None else REGISTRY,
              load_errors=LOAD_ERRORS if registry is None else {})
    kw = {} if runner is None else {"runner": runner}
    jobs = JobManager(app, env=env, **kw)
    return Server(port, app, jobs)


def serve(port: int = DEFAULT_PORT) -> None:
    srv = make_server(port)

    def _term(*_):                                 # kill / 關終端：與 Ctrl+C 一樣收尾
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _term)
    print(f"分析平台已啟動：http://{HOST}:{srv.server_address[1]}/  （Ctrl+C 停止）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.jobs.shutdown()
        srv.server_close()
