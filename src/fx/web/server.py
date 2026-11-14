"""分析平台的 HTTP 服務：標準庫 ThreadingHTTPServer，只綁 127.0.0.1。"""
from __future__ import annotations

import gzip
import hashlib
import json
import hmac
import re
import secrets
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
# index.html 裡引用的本地樣式和腳本（vendor 除外，文件名已帶版本）加上內容指紋 ?v=…：
# 前端文件一改，普通刷新拿到的新 index.html 就指向新地址，不會用到舊腳本。
ASSET_REF_RE = re.compile(r'((?:src|href)="/static/)((?!vendor/)[A-Za-z0-9_./-]+\.(?:js|css))"')


def _fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


TOKEN_HEADER = "X-FX-Token"
TOKEN_PLACEHOLDER = "__FX_TOKEN__"
GEN_CODE_RE = r"([a-z][a-z0-9_]{0,47})"
CONSOLE_PATHS = {"/api/status", "/api/overview", "/api/data", "/api/data/quality", "/api/system", "/api/strategies",
                 "/api/live", "/api/live/bars"}


def render_index(token: str = "") -> bytes:
    text = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace(TOKEN_PLACEHOLDER, token)

    def sub(m):
        f = STATIC_DIR / m.group(2)
        v = _fingerprint(f.read_bytes()) if f.is_file() else "0"
        return f'{m.group(1)}{m.group(2)}?v={v}"'
    return ASSET_REF_RE.sub(sub, text).encode("utf-8")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, app: App, jobs: JobManager, gen=None, token: str | None = None, console=None):
        self.app = app
        self.jobs = jobs
        self.gen = gen
        self.console = console
        self.inbox = None
        from ..shadow.workstations import Workstations
        self.shadow_workers = Workstations()
        from .optimize_manager import Optimizer
        self.optimizer = Optimizer(jobs)
        # 服務啟動時生成、嵌在頁面裡的一次性令牌：策略生成的寫操作、重新計算質量統計必須帶上
        # （防跨站請求觸發本機代理運行或耗時計算）
        self.token = token or secrets.token_urlsafe(32)
        super().__init__((HOST, port), Handler)
        if console is not None:
            console.address = f"http://{HOST}:{self.server_address[1]}/"

    def server_close(self):
        self.optimizer.close()
        if self.inbox is not None:
            self.inbox.shutdown()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):            # 只記錯誤，免得終端被刷屏
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ── 輸出 ─────────────────────────────────────────────
    def _send(self, status: int, body: bytes, ctype: str, *, cache: bool = False, etag: bool = False):
        """cache：vendor 文件（文件名帶版本），可緩存一小時。etag：頁面與前端文件，每次向服務器確認（no-cache），
        內容沒變回 304；API 回應一律 no-store。"""
        tag = None
        if etag:
            tag = '"' + _fingerprint(body) + '"'
            if tag in [x.strip() for x in (self.headers.get("If-None-Match") or "").split(",")]:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if len(body) > 32_768 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, compresslevel=5)
            enc = True
        else:
            enc = False
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600" if cache else ("no-cache" if etag else "no-store"))
        if tag:
            self.send_header("ETag", tag)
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
            if method == "POST":                  # 請求體可能沒讀：不再在這條連接上讀下一個請求
                self.close_connection = True
            self._json(e.status, {"error": e.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:                    # noqa: BLE001 - 對外只給一句話，細節進終端
            sys.stderr.write(f"服務內部錯誤：{type(e).__name__}: {e}\n")
            try:
                self._json(500, {"error": "服務內部錯誤，請看啟動平台的終端輸出"})
            except OSError:
                pass

    def _read_json(self, limit: int):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype != "application/json":           # 逼跨站請求走預檢，而我們不回應預檢
            raise ApiError(415, "請求格式不對")
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > limit:
            raise ApiError(413 if n > limit else 400, "請求內容為空或過大")
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "請求內容不是有效的 JSON") from None

    def _check_token(self):
        tok = self.headers.get(TOKEN_HEADER) or ""
        if not hmac.compare_digest(tok.encode(), self.server.token.encode()):
            raise ApiError(403, "頁面已過期或請求不是從本頁面發出的，請刷新頁面後再試")

    def _console(self, method: str, path: str, q: dict | None = None):
        """後台控制台：全部只讀，只有「重新計算數據質量統計」是 POST（要令牌、只讀數據、結果寫不入庫的緩存）。"""
        con = self.server.console
        if con is None:
            raise ApiError(404, "沒有這個接口")
        if method == "POST":
            if path != "/api/data/quality":
                raise ApiError(405, "不支持的請求")
            self._check_token()
            body = self._read_json(4096)
            if not isinstance(body, dict):
                raise ApiError(400, "請求格式不對")
            return con.quality_trigger()
        if path == "/api/status":
            return con.status()
        if path == "/api/overview":
            return con.overview()
        if path == "/api/data":
            return con.data()
        if path == "/api/data/quality":
            return con.quality_status()
        if path == "/api/system":
            return con.system()
        if path == "/api/live":
            return con.live()
        if path == "/api/live/bars":
            return con.live_bars(q or {})
        if path == "/api/strategies":
            return con.strategies()
        m = re.fullmatch(r"/api/strategies/" + GEN_CODE_RE, path)
        if m:
            return con.strategy_detail(m.group(1))
        m = re.fullmatch(r"/api/strategies/" + GEN_CODE_RE + r"/samples/([^/]{1,200})", path)
        if m:
            return con.sample_report(m.group(1), m.group(2))
        if path.startswith("/api/strategies/"):
            raise ApiError(400, "策略代號格式不對")
        raise ApiError(404, "沒有這個接口")

    def _gen(self, method: str, path: str):
        from ..genflow.flow import COPY_MAX, FlowError
        gen = self.server.gen
        if gen is None:
            raise ApiError(404, "策略生成沒有啟用")
        try:
            repair = re.fullmatch(r"/api/gen/" + GEN_CODE_RE + r"/repair", path)
            if method == "GET":
                if path == "/api/gen":
                    return 200, gen.list()
                if repair:
                    return 200, gen.repair_source(repair.group(1))
                m = re.fullmatch(r"/api/gen/" + GEN_CODE_RE, path)
                if m:
                    return 200, gen.detail(m.group(1))
                raise ApiError(404, "沒有這個接口")
            self._check_token()
            cfg = gen.cfg
            limit = 262_144
            if path == "/api/gen/import":
                limit = int(cfg.upload_max_kb) * 1024 * int(cfg.upload_max_files) * 2 + 65_536
            elif repair:
                limit = 6 * COPY_MAX + 4096
            body = self._read_json(limit)
            if not isinstance(body, dict):
                raise ApiError(400, "請求格式不對")
            if repair:
                return 200, gen.save_repair(repair.group(1), body)
            if path == "/api/gen/import":
                return 200, gen.import_items(body.get("items"), bool(body.get("auto_freeze")))
            if path == "/api/gen/start":
                return 200, gen.start(body.get("codes"))
            if path == "/api/gen/cancel":
                return 200, gen.cancel(body.get("codes"))
            if path == "/api/gen/resume":
                return 200, gen.resume_queue()
            if path == "/api/gen/provider":
                return 200, gen.select_provider(body.get("provider"))
            if path == "/api/gen/agents":
                return 200, gen.select_agents(body.get("roles"))
            m = re.fullmatch(r"/api/gen/" + GEN_CODE_RE + r"/(ruling|freeze|rerun)", path)
            if m:
                code, act = m.group(1), m.group(2)
                if act == "ruling":
                    return 200, gen.submit_ruling(code, body)
                if act == "freeze":
                    return 200, gen.request_freeze(code)
                step = body.get("step")
                if not isinstance(step, str):
                    raise ApiError(400, "沒有指明重跑哪一步")
                return 200, gen.rerun(code, step)
            raise ApiError(404, "沒有這個接口")
        except FlowError as e:
            raise ApiError(e.status, e.message) from None

    def _inbox(self, method: str, path: str, q: dict):
        from ..inbox.plan import PlanError

        inbox = self.server.inbox
        if inbox is None:
            raise ApiError(404, "收件庫沒有啟用")
        try:
            if method == "GET":
                if path == "/api/inbox":
                    return 200, inbox.list()
                if path == "/api/inbox/idea":
                    return 200, inbox.detail(q.get("key"))
                if path == "/api/inbox/plan":
                    return 200, inbox.plan.status()
            else:
                self._check_token()
                body = self._read_json(65_536)
                if not isinstance(body, dict):
                    raise ApiError(400, "請求格式不對")
                if path == "/api/inbox/scan":
                    return 200, inbox.rescan()
                if path == "/api/inbox/mark":
                    return 200, inbox.mark(body.get("keys"), body.get("mark"))
                if path == "/api/inbox/plan":
                    return 200, inbox.create(body.get("keys"), body.get("settings"))
                actions = {"/api/inbox/plan/pause": inbox.plan.pause, "/api/inbox/plan/resume": inbox.plan.resume,
                           "/api/inbox/plan/cancel": inbox.plan.cancel}
                if action := actions.get(path):
                    return 200, action()
            raise ApiError(404, "沒有這個收件庫接口")
        except PlanError as e:
            raise ApiError(e.status, e.message) from None

    def _api(self, method: str, path: str, q: dict):
        app, jobs = self.server.app, self.server.jobs
        opt = re.fullmatch(r"/api/optimize/" + GEN_CODE_RE + r"(?:/([0-9a-f]{12}))?", path)
        if opt:
            code, batch_id = opt.groups()
            if method == "GET":
                if batch_id:
                    return 200, self.server.optimizer.get(code, batch_id)
                from ..data.config import settings
                from ..shadow.hosts import load_hosts
                workers = self.server.shadow_workers.list(load_hosts(settings()))
                return 200, self.server.optimizer.describe(code, workers)
            if method == "POST" and batch_id is None:
                self._check_token()
                return 202, self.server.optimizer.submit(code, self._read_json(65536))
            if method == "POST" and batch_id:
                self._check_token()
                self._read_json(1024)
                return 202, self.server.optimizer.retry_memory(code, batch_id)
            raise ApiError(405, "不支持的請求")
        if path in ("/api/shadow/workers", "/api/shadow/assign", "/api/shadow/deploy"):
            from ..data.config import settings
            from ..shadow.assignments import assign, read_assignments
            from ..shadow.hosts import load_hosts
            from ..shadow.runner import journal_root

            cfg = settings()
            root, hosts = journal_root(cfg), load_hosts(cfg)
            if path.endswith("/workers") and method == "GET":
                runtime, wheels = self.server.shadow_workers.package(cfg)
                return 200, {"workers": self.server.shadow_workers.list(hosts), "assignments": read_assignments(root),
                             "deploy_supported": runtime.is_file() and wheels.is_dir()}
            if path.endswith("/deploy") and method == "POST":
                self._check_token()
                body = self._read_json(4096)
                worker = body.get("worker") if isinstance(body, dict) else None
                if not isinstance(worker, str) or worker not in hosts:
                    raise ApiError(400, "找不到工作站")
                try:
                    self.server.shadow_workers.install(hosts[worker], cfg)
                except ValueError as e:
                    raise ApiError(409, str(e)) from None
                return 202, {"ok": True}
            if path.endswith("/assign") and method == "POST":
                self._check_token()
                body = self._read_json(4096)
                if not isinstance(body, dict) or set(body) != {"pipeline", "worker"}:
                    raise ApiError(400, "請提供管道和工作站")
                try:
                    return 200, assign(root, hosts, body["pipeline"], body["worker"])
                except ValueError as e:
                    raise ApiError(400, str(e)) from None
            raise ApiError(405, "不支持的請求")
        if method == "GET" and (path == "/api/shadow" or path.startswith("/api/shadow/")):
            from ..shadow.runner import journal_for, journal_root, journals

            root = journal_root()
            if path == "/api/shadow":
                rows = [{"config": cfg, "status": state} for cfg, state in (j.info() for j in journals(root))]
                return 200, rows
            try:
                journal = journal_for(root, path.removeprefix("/api/shadow/"))
            except ValueError as e:
                raise ApiError(400, str(e)) from None
            if not journal.path.is_file():
                raise ApiError(404, "找不到影子管道")
            return 200, journal.read_snapshot()
        if path == "/api/gen" or path.startswith("/api/gen/"):
            return self._gen(method, path)
        if path == "/api/inbox" or path.startswith("/api/inbox/"):
            return self._inbox(method, path, q)
        if path in CONSOLE_PATHS or path.startswith("/api/strategies/"):
            return self._console(method, path, q)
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
            if path == "/api/screen":
                return api.screen_list(app)
            m = re.fullmatch(r"/api/screen/([a-z][a-z0-9_]{0,47})", path)
            if m:
                return api.screen_detail(app, m.group(1))
            if path.startswith("/api/screen/"):
                raise ApiError(400, "策略代號格式不對")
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
        vendor = "/vendor/" in f.as_posix()
        body = render_index(self.server.token) if rel == "index.html" else f.read_bytes()
        self._send(200, body, MIME[f.suffix], cache=vendor, etag=not vendor)


def make_server(port: int = DEFAULT_PORT, *, runs_dir=None, data_dir=None, segments=None,
                symbols=None, registry=None, runner=None, env=None, strategies_dir=None, gen=None,
                token: str | None = None, console_opts: dict | None = None, inbox_opts: dict | None = None) -> Server:
    from ..data import config
    from ..strategies import LOAD_ERRORS, REGISTRY

    st = config.settings() if segments is None else None
    app = App(runs_dir=runs_dir or config.path("runs_dir"), data_dir=data_dir or config.data_dir(),
              segments=segments if segments is not None else st["segments"],
              symbols=symbols if symbols is not None else config.symbols(),
              registry=registry if registry is not None else REGISTRY,
              load_errors=LOAD_ERRORS if registry is None else {}, strategies_dir=strategies_dir)
    kw = {} if runner is None else {"runner": runner}
    jobs = JobManager(app, env=env, **kw)
    if gen is None:
        from ..genflow.flow import Flow
        from ..strategies import BUILTIN
        gen = Flow(app.strategies_dir, symbols=app.symbols, data_dir=app.data_dir, reserved=set(BUILTIN))
    from .console import Console
    console = Console(app, gen=gen, **(console_opts or {}))
    server = Server(port, app, jobs, gen=gen, token=token, console=console)
    if inbox_opts is not None:
        from ..inbox.service import Inbox
        server.inbox = Inbox(gen, **inbox_opts)
    server.optimizer.start()
    return server


def serve(port: int = DEFAULT_PORT) -> None:
    from ..data.config import ROOT

    srv = make_server(port, inbox_opts={"directory": ROOT / "收件",
                                      "plan_path": ROOT / ".cache" / "inbox" / "轉換計劃.json"})

    def _term(*_):                                 # kill / 關終端：與 Ctrl+C 一樣收尾
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _term)
    print(f"分析平台已啟動：http://{HOST}:{srv.server_address[1]}/  （Ctrl+C 停止）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            srv.server_close()
        finally:
            try:
                srv.optimizer.close()
            finally:
                try:
                    srv.jobs.shutdown()
                finally:
                    if srv.gen is not None:
                        # 留時間給 CLI 的取消監控停止子程序並寫入中斷狀態。
                        srv.gen.shutdown(timeout=8)
