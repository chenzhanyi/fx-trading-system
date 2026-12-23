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
import time
from contextlib import ExitStack
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, RLock, Thread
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
EXTERNAL_INTAKE_PATH = "/api/inbox/external"
EXTERNAL_VALIDATION_PATH = "/api/external-validation"
PROJECTION_PATH = "/api/projection"
RISK_PATH = "/api/risk/account"
RISK_COMPARE_REPORTS_PATH = RISK_PATH + "/compare-reports"
SPREAD_REPORTS_PATH = "/api/data/spread-reports"
INDEPENDENT_OPERATIONS_POSTS = {"/api/operations/recovery/ack", "/api/operations/connectivity"}
MANAGEMENT_DRAIN_CAP = 1024 * 1024
MANAGEMENT_DRAIN_DEADLINE_S = 2.0
BATCH_CONTROL_PATH = re.compile(r"/api/batches/([A-Za-z0-9][A-Za-z0-9_.:-]{0,159})/(pause|resume|cancel)")
BATCH_REVIEW_PATH = re.compile(r"/api/batches/(main:[0-9]{3})/(ledger-review|first-round-review)")
LEGACY_REVIEW_PATH = re.compile(r"/api/screen/" + GEN_CODE_RE + r"/legacy-review")
FORMAL_TUNING_PATH = re.compile(r"/api/screen/" + GEN_CODE_RE + r"/tuning")
RESEARCH_PROMOTION_PATH = re.compile(r"/api/optimize/" + GEN_CODE_RE + r"/([0-9a-f]{12})/promotion")
CONSOLE_PATHS = {"/api/status", "/api/overview", "/api/data", "/api/data/quality", "/api/data/tracking", "/api/data/recent",
                 "/api/system", "/api/strategies",
                 "/api/regime/status", "/api/selector/stability",
                 "/api/live", "/api/live/bars", "/api/live/collection", "/api/operations", "/api/batches"}


def render_index(token: str = "") -> bytes:
    text = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace(TOKEN_PLACEHOLDER, token)

    def sub(m):
        f = STATIC_DIR / m.group(2)
        v = _fingerprint(f.read_bytes()) if f.is_file() else "0"
        return f'{m.group(1)}{m.group(2)}?v={v}"'
    return ASSET_REF_RE.sub(sub, text).encode("utf-8")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, app: App, jobs: JobManager, gen=None, token: str | None = None, console=None,
                 screen_runner=None, workstation_checks=False, auto_screen=False,
                 batch_manager=None, operations_snapshot=None, operations_pull=None,
                 operations_quiesce=None, operations_release=None, external_intake_root: Path | None = None,
                 research=None, research_owner_fd=None, job_options=None):
        self.app = app
        self.research = research
        self._headless = research_owner_fd is not None
        self.jobs = jobs
        self.gen = gen
        self.console = console
        self.portfolio_monitor = None
        self.external_intake_root = external_intake_root
        # Managed operations are injected as in-process adapters. The HTTP server
        # never shells out to a manager that calls back into this same server.
        self.batch_manager = batch_manager
        self.operations_snapshot = operations_snapshot
        self.operations_pull = operations_pull
        self.operations_quiesce = operations_quiesce
        self.operations_release = operations_release
        self._admission_lock = RLock()
        self._admission_closed = False
        self._quiesce_token = None
        from ..operations.admission import AdmissionGate, ResearchAdmissionGate
        gate = ResearchAdmissionGate if self._headless else AdmissionGate
        self.admission_gate = gate(app.runs_dir / "_operations")
        self._quiesce_token = self.admission_gate.owner_token()
        self._admission_closed = self._quiesce_token is not None
        self.inbox = None
        self.inbox_drop = None
        self.token = token or secrets.token_urlsafe(32)
        self.auto_enroller = None
        if research is not None:
            self.shadow_workers = self.screen_jobs = research
            super().__init__((HOST, port), Handler)
            if console is not None:
                console.address = f"http://{HOST}:{self.server_address[1]}/"
            return
        from ..shadow.workstations import Workstations
        self.shadow_workers = Workstations()
        from .optimize_manager import Optimizer
        from ..compute_pool import ComputePool
        # 算力池：影子管道的落點與篩選／調優的派發共用同一本賬（每台工作站的記憶體預算）
        pool_options, queue_options = {}, {}
        if self._headless:
            from .optimize_remote import pending_remote_reservations
            pool_options["pending_remote"] = pending_remote_reservations
            queue_options["owner_fd"] = app.research_owner_fd = research_owner_fd
        worker_slots = self.compute_pool = ComputePool(inventory=self._pool_inventory, shadow=self._pool_shadow,
                                                      **pool_options)
        if self._headless:
            self.jobs = jobs = JobManager(app, admission=self.admission_gate, worker_slots=worker_slots, **job_options)
        self.optimizer = Optimizer(jobs, worker_slots=worker_slots, admission=self.admission_gate,
                                   worker_inventory=self._pool_inventory,
                                   retry_scope=lambda batch: self.formal_tuning.retry_scope(batch))
        if not self._headless:
            super().__init__((HOST, port), Handler)
        from .screen_jobs import ScreenJobManager
        from .market_prewarm import MarketPrewarm
        try:
            self.screen_jobs = ScreenJobManager(
                app.strategies_dir, app.data_dir, state_dir=app.runs_dir / "_screen",
                auto_enabled=auto_screen,
                worker_inventory=self.screen_worker_inventory, worker_slots=worker_slots,
                dispatch_inventory=self.screen_dispatch_inventory if workstation_checks else None,
                admission=self.admission_gate, **queue_options,
                **({"runner": screen_runner} if screen_runner is not None else {}),
            )
            self.market_prewarm = MarketPrewarm(app.data_dir, state_dir=app.runs_dir / "_screen" / "market-prewarm",
                                                **({"admission": self.admission_gate, **queue_options} if self._headless else {}))
        except BaseException:
            try:
                if hasattr(self, "screen_jobs"):
                    self.screen_jobs.shutdown()
            finally:
                if self._headless:
                    self.jobs.shutdown()
                else:
                    super().server_close()
            raise
        self._workstation_stop = Event()
        self._workstation_wake = Event()
        from .formal_tuning import FormalTuning
        self.formal_tuning = FormalTuning(self)
        self._auto_screen_status = {"state": "starting", "last_checked": None}
        self._workstation_thread = None
        self._cancel_reconcile_thread = None
        if workstation_checks or self.screen_jobs.auto_enabled:
            self._start_heartbeat()
        if workstation_checks:
            # 遠端取消未確認的紀錄：定期重新確認並清掉已確認的（同一個停止信號）
            self._cancel_reconcile_thread = Thread(target=self._cancel_reconcile_loop, daemon=True,
                                                   name="remote-cancel-reconcile")
            self._cancel_reconcile_thread.start()
        if console is not None and not self._headless:
            console.address = f"http://{HOST}:{self.server_address[1]}/"
        self.auto_enroll_inventory = self.screen_worker_inventory

    def auto_enroll_scan(self):
        from ..data import config
        from ..shadow.enroll import scan
        from ..shadow.hosts import load_hosts
        from ..shadow.runner import journal_root, registration_symbols

        from ..operations.admission import AdmissionClosed
        try:
            with self.admission_gate.work_lease("shadow-auto-enroll-scan"):
                cfg = config.settings()
                try:
                    hosts = load_hosts(cfg)
                except ValueError:
                    hosts = {}
                return scan(journal_root(cfg), self.app.strategies_dir, cfg, registration_symbols(),
                            inventory=self.auto_enroll_inventory, hosts=hosts,
                            bridge_view=self.console.bridge_view if self.console is not None else None,
                            bursts=self.compute_pool.bursts(),
                            local_free=self.compute_pool.local_free)
        except AdmissionClosed:
            return {"state": "waiting_for_admission"}

    def _pool_inventory(self):
        """Last probe rows (never starts an SSH probe) for the compute ledger."""
        try:
            return self.shadow_workers.cached(self._configured_workers())
        except ValueError:
            return []

    @staticmethod
    def _pool_shadow():
        """Current shadow pipelines, their workstation assignments and the configured hosts."""
        from ..data.config import settings
        from ..shadow.assignments import read_assignments
        from ..shadow.hosts import load_hosts
        from ..shadow.runner import journal_root, journals

        cfg = settings()
        root = journal_root(cfg)
        try:
            hosts = load_hosts(cfg)
        except ValueError:
            hosts = {}
        try:
            assignments = read_assignments(root)
        except ValueError:
            assignments = {}
        return [j.directory.name for j in journals(root)], assignments, hosts

    def _start_heartbeat(self):
        if self._workstation_thread is None:
            self._workstation_thread = Thread(target=self._workstation_heartbeat, daemon=True,
                                              name="workstation-heartbeat")
            self._workstation_thread.start()

    def auto_screen_status(self):
        enabled = self.screen_jobs.auto_enabled
        status = dict(self._auto_screen_status, enabled=enabled)
        if self.formal_tuning.error:
            status["formal_tuning_error"] = self.formal_tuning.error
        if not enabled:
            status["state"] = "disabled"
        elif self._admission_closed:
            status["state"] = "maintenance"
        return status

    def set_auto_screen(self, enabled):
        if self.screen_jobs.auto_enabled != enabled:
            self.screen_jobs.set_auto_enabled(enabled)
            self._auto_screen_status = {"state": "starting", "last_checked": None}
            if enabled:
                self._workstation_wake.set()
                self._start_heartbeat()
        return self.auto_screen_status()

    def _workstation_heartbeat(self):
        next_scan = 0.0
        while not self._workstation_stop.is_set():
            if self._workstation_wake.is_set():
                self._workstation_wake.clear()
                next_scan = 0.0
            try:
                hosts = self.screen_worker_inventory()
                try:
                    from ..shadow.placement_sampler import observe
                    observe(self, hosts)
                except Exception as exc:
                    print(f"影子負載採樣暫停（{type(exc).__name__}）", flush=True)
                if self.screen_jobs.auto_enabled and time.monotonic() >= next_scan:
                    next_scan = time.monotonic() + 30
                    self._auto_screen_scan(hosts)
            except Exception as exc:
                if self.screen_jobs.auto_enabled:
                    self._auto_screen_status = {"state": "error", "last_checked": int(time.time()),
                                                "message": f"自動送篩檢查失敗（{type(exc).__name__}）"}
                    print(f"自動送篩檢查失敗：{type(exc).__name__}: {exc}", file=sys.stderr)
            self._workstation_wake.wait(10)

    def _auto_screen_scan(self, hosts):
        from ..operations.admission import AdmissionClosed
        from ..operations.batches import BatchOperations
        if not self.screen_jobs.auto_enabled:
            return []
        if self._admission_closed:
            self._auto_screen_status = {"state": "maintenance", "last_checked": int(time.time())}
            return []
        try:
            with self.admission_gate.work_lease("screen-auto-dispatch"):
                members = BatchOperations.screen_members(self.app.strategies_dir.parent / ".cache")
                generating = getattr(self.gen, "is_active", None)
                candidates = [d for d in api._strategy_dirs(self.app) if not (generating and generating(d.name))]
                jobs = self.screen_jobs.submit_available(self.formal_tuning.native_candidates(candidates, members), hosts,
                                                         batch_members=members)
                self.formal_tuning.schedule(candidates, hosts)
        except AdmissionClosed:
            self._auto_screen_status = {"state": "maintenance", "last_checked": int(time.time())}
            return []
        self._auto_screen_status = {"state": "enabled", "last_checked": int(time.time())}
        return jobs

    def _active_optimize_tags(self):
        """Tags of tuning cases currently marked running (read from batch files, no lock held)."""
        return {f"opt-{b['id']}-{c['id']}" for b in self.optimizer._batches()
                for c in b.get("cases", ()) if c.get("status") == "running"}

    def _cancel_reconcile_loop(self):
        from .optimize_remote import (RECONCILE_FIRST_DELAY_S, RECONCILE_INTERVAL_S,
                                      reconcile_cancel_uncertain)
        delay = RECONCILE_FIRST_DELAY_S
        while not self._workstation_stop.wait(delay):
            reconcile_cancel_uncertain(active_tags_fn=self._active_optimize_tags,
                                       stop=self._workstation_stop)
            delay = RECONCILE_INTERVAL_S

    @staticmethod
    def _configured_workers():
        from ..data.config import settings
        from ..shadow.hosts import load_hosts

        return load_hosts(settings())

    def offnetwork_visibility(self):
        """Read cached workstation/bridge signals; never wait for an SSH request."""
        from ..data.config import settings
        from ..shadow.hosts import load_hosts
        from .offnetwork import DEMO_SOURCE, HOME_SOURCES, HOME_WORKER, default_route_ipv4, evaluate

        cfg = settings()
        home = ((cfg.get("shadow") or {}).get("home_network") or {})
        if not isinstance(home, dict) or home.get("worker_id") != HOME_WORKER or home.get("source") not in HOME_SOURCES:
            home_network = None
        else:
            home_network = home.get("network")
        try:
            hosts = load_hosts(cfg)
        except ValueError:
            hosts = {}
        worker_probe = next((r for r in self.shadow_workers.cached(hosts) if r["id"] == HOME_WORKER), None)
        worker_host = hosts.get(HOME_WORKER).host if HOME_WORKER in hosts else None
        demo = None
        if self.console is not None:
            bridge_sources = self.console.bridge_view().get("sources", [])
            demo = next((s for s in bridge_sources
                         if s.get("id") == HOME_WORKER or s.get("workstation") == HOME_WORKER), None)
            if demo is None:
                fallback_ids = {s for s in ((home.get("source") if isinstance(home, dict) else None), DEMO_SOURCE) if s}
                demo = next((s for s in bridge_sources if s.get("id") in fallback_ids), None)
            if demo is not None:
                demo = {**demo, "timeout_s": 3 * int(((cfg.get("bridge") or {}).get("heartbeat_s") or 10))}
        result = evaluate(home_network=home_network, worker_host=worker_host, worker_probe=worker_probe, demo_source=demo,
                        vpn_host=home.get("vpn_host") if isinstance(home, dict) else None,
                        default_route=default_route_ipv4())
        result["feed_fresh_s"] = float(((cfg.get("bridge") or {}).get("live_max_delay_s") or 180))
        if result["offnetwork"]:
            from ..shadow.runner import journal_root, journals
            from .offnetwork import pipeline_is_offline
            root = journal_root(cfg)
            result["stopped_pipelines"] = [
                {"id": pipeline["id"], "as_of": status.get("as_of")}
                for pipeline, status in (j.info() for j in journals(root))
                if pipeline_is_offline(pipeline, {**result, "pipeline_status": status})
            ]
        return result

    @staticmethod
    def _screen_inventory(rows):
        return [dict(row, state="paused")
                if row["state"] == "ready" and (row.get("client") or {}).get("accepting") is False
                else row for row in rows]

    def screen_worker_inventory(self):
        return self._screen_inventory(self.shadow_workers.list(self._configured_workers()))

    def screen_dispatch_inventory(self):
        return self._screen_inventory(self.shadow_workers.dispatch_inventory(self._configured_workers()))

    def server_close(self):
        batch_scheduler = getattr(self, "batch_scheduler", None)
        if batch_scheduler is not None:
            batch_scheduler.stop()
        if self.research is not None:
            return super().server_close()
        self._workstation_stop.set()
        self._workstation_wake.set()
        if self._workstation_thread is not None:
            self._workstation_thread.join()
        self.formal_tuning.close()
        if getattr(self, "_cancel_reconcile_thread", None) is not None:
            self._cancel_reconcile_thread.join(timeout=30)
        self.optimizer.stop.set()
        self.optimizer.wake.set()
        prewarm = Thread(target=self.market_prewarm.shutdown, daemon=True, name="screen-cache-shutdown")
        optimizer = Thread(target=self.optimizer.close, daemon=True, name="optimizer-shutdown")
        prewarm.start()
        optimizer.start()
        if self.inbox_drop is not None:
            self.inbox_drop.shutdown()
        try:
            if self.inbox is None or self.inbox is self.gen:
                self.screen_jobs.shutdown()
            else:
                screen = Thread(target=self.screen_jobs.shutdown, daemon=True, name="screen-shutdown")
                screen.start()
                try:
                    self.inbox.shutdown()
                finally:
                    screen.join()
        finally:
            prewarm.join()
            optimizer.join()
            if not self._headless:
                super().server_close()


def _generation_request(handler, method, path, key=None):
    from ..genflow import endpoint
    from ..genflow.flow import COPY_MAX, FlowError
    from ..genflow.service import GenerationClient
    from ..inbox.plan import PlanError

    server = handler.server
    gen, inbox = getattr(server, "gen", None), getattr(server, "inbox", None)
    remote = isinstance(gen, GenerationClient)
    try:
        if method == "GET":
            if remote:
                return 200, gen.read(path, key)
            return 200, endpoint.view(gen, inbox, getattr(server, "inbox_drop", None), path, key)
        handler._check_token()
        limit = 65_536 if path.startswith("/api/inbox") else 262_144
        if path == "/api/gen/import":
            limit = int(gen.cfg.upload_max_kb) * 1024 * int(gen.cfg.upload_max_files) * 2 + 65_536
        elif path.endswith("/repair"):
            limit = 6 * COPY_MAX + 4096
        body = handler._read_json(limit)
        if not isinstance(body, dict):
            raise ApiError(400, "請求格式不對")
        return 200, gen.change(path, body) if remote else endpoint.change(gen, inbox, path, body)
    except (FlowError, PlanError) as exc:
        raise ApiError(exc.status, exc.message) from None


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
            u = urlsplit(self.path)
            path = unquote(u.path)
            if method == "POST" and path in INDEPENDENT_OPERATIONS_POSTS:
                self._management_body_stream = self._prime_management_body()
            if not self._host_ok():
                raise ApiError(403, "只接受本機訪問")
            q = {k: v[-1] for k, v in parse_qs(u.query).items()}
            if not path.startswith("/api/"):
                if method != "GET":
                    raise ApiError(405, "不支持的請求")
                return self._static(path)
            if path.startswith("/api/diag/") and method != "GET":
                raise ApiError(405, "診斷頁面只接受讀取請求")
            if (self._is_projection(path) or self._is_risk(path) or
                    path in INDEPENDENT_OPERATIONS_POSTS or path == SPREAD_REPORTS_PATH):
                # Recovery notices and connectivity probes are safe during a drain and do not admit work.
                status, obj = self._api(method, path, q)
            elif method == "POST" and path == "/api/operations/assistant":
                # 助手只讀快照並提出待確認的動作（動作另經原接口確認與准入）；模型呼叫不佔工作租約，排空時也可查詢。
                status, obj = self._api(method, path, q)
            elif method == "POST" and (path == EXTERNAL_VALIDATION_PATH
                                       or BATCH_REVIEW_PATH.fullmatch(path) or LEGACY_REVIEW_PATH.fullmatch(path)
                                       or RESEARCH_PROMOTION_PATH.fullmatch(path)):
                from ..operations.admission import AdmissionClosed
                try:
                    # Admit under the server lock, then run backtest work without
                    # holding that lock so status and other POST paths remain responsive.
                    with ExitStack() as stack:
                        with self.server._admission_lock:
                            if self.server._admission_closed:
                                raise ApiError(409, "控制台正處於停止服務排空階段，暫不接受新作業")
                            stack.enter_context(self.server.admission_gate.work_lease(f"http:{path}"))
                        status, obj = self._api(method, path, q)
                except AdmissionClosed as exc:
                    raise ApiError(409, str(exc)) from None
            elif method == "POST" and self._is_packages(path):
                # 策略包：核准後要經 SSH 推送（可能數十秒），不在准入鎖內跑；排空時照樣拒收新動作。
                with self.server._admission_lock:
                    if self.server._admission_closed:
                        raise ApiError(409, "控制台正處於停止服務排空階段，暫不接受新作業")
                status, obj = self._api(method, path, q)
            elif method == "POST" and path not in ("/api/operations/quiesce", "/api/operations/quiesce/release"):
                with self.server._admission_lock:
                    if self.server._admission_closed and not self._safe_during_quiesce(path):
                        raise ApiError(409, "控制台正處於停止服務排空階段，暫不接受新作業")
                    # Batch control validates its displayed version under its own lock
                    # before acquiring a durable work lease. The generic lease here
                    # would write admission state before stale requests are rejected.
                    if BATCH_CONTROL_PATH.fullmatch(path):
                        status, obj = self._api(method, path, q)
                    # 離線收件自行原子存檔，勿在 runs/_operations 登記工作租約。
                    elif self._safe_during_quiesce(path) or self._is_external_intake(path) or self._is_live_mount(path):
                        status, obj = self._api(method, path, q)
                    else:
                        from ..operations.admission import AdmissionClosed
                        try:
                            with self.server.admission_gate.work_lease(f"http:{path}"):
                                status, obj = self._api(method, path, q)
                        except AdmissionClosed as exc:
                            raise ApiError(409, str(exc)) from None
            else:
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
        finally:
            # The prebuffer belongs to one dispatch only, including non-JSON exits.
            self.__dict__.pop("_management_body_stream", None)

    @staticmethod
    def _is_external_intake(path: str) -> bool:
        return path == EXTERNAL_INTAKE_PATH or path.startswith(EXTERNAL_INTAKE_PATH + "/")

    @staticmethod
    def _is_projection(path: str) -> bool:
        return path == PROJECTION_PATH or path.startswith(PROJECTION_PATH + "/")

    @staticmethod
    def _is_live_mount(path: str) -> bool:
        from .live_mounts import MOUNTS_PATH
        return path == MOUNTS_PATH or path.startswith(MOUNTS_PATH + "/")

    @staticmethod
    def _is_packages(path: str) -> bool:
        from .packages import PACKAGES_PATH
        return path == PACKAGES_PATH or path.startswith(PACKAGES_PATH + "/")

    @staticmethod
    def _is_risk(path: str) -> bool:
        return path == RISK_PATH or path.startswith(RISK_PATH + "/")

    @staticmethod
    def _safe_during_quiesce(path: str) -> bool:
        return (path in INDEPENDENT_OPERATIONS_POSTS
                or path in {"/api/inbox/plan/pause", "/api/inbox/plan/cancel", "/api/inbox/repairs/cancel", "/api/gen/cancel",
                            "/api/screen/auto-dispatch"}
                or bool(re.fullmatch(r"/api/screen/jobs/[0-9a-f]{12}/cancel", path))
                or bool(re.fullmatch(r"/api/batches/[^/]+/(pause|cancel)", path)))

    def _read_json(self, limit: int, *, allow_empty: bool = False):
        if allow_empty and self.headers.get("Transfer-Encoding"):
            raise ApiError(400, "請求長度格式不對")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "請求長度格式不對") from None
        if allow_empty and n == 0:
            return {}
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype != "application/json":           # 逼跨站請求走預檢，而我們不回應預檢
            raise ApiError(415, "請求格式不對")
        if n <= 0 or n > limit:
            raise ApiError(413 if n > limit else 400, "請求內容為空或過大")
        stream = getattr(self, "_management_body_stream", self.rfile)
        raw = stream.read(n)
        if len(raw) != n:
            raise ApiError(400, "請求內容長度不足")
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ApiError(400, "請求內容不是有效的 JSON") from None

    def _prime_management_body(self):
        """Buffer bounded management request bodies before dispatch can reject them."""
        lengths = self.headers.get_all("Content-Length") or []
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            raise ApiError(400, "請求長度格式不對")  # Ambiguous framing: leave bytes untouched.
        try:
            length = int(lengths[0]) if lengths else 0
        except (ValueError, TypeError):
            raise ApiError(400, "請求長度格式不對") from None
        if length == 0:
            return BytesIO()
        if length < 0:
            raise ApiError(400, "請求內容為空或過大")
        connection = getattr(self, "connection", None)
        try:
            # Real sockets can stall mid-body. Keep this scoped to these two short
            # management requests; in-memory handler tests have no connection API.
            old_timeout = connection.gettimeout()
            connection.settimeout(MANAGEMENT_DRAIN_DEADLINE_S)
        except (AttributeError, OSError):
            connection = None
        oversized = length > 64 * 1024
        try:
            if oversized:
                # Drain a bounded portion before returning 413. Bound both bytes
                # and wall time; reducing socket timeout before every read prevents
                # a peer from extending the deadline by dripping one byte at a time.
                stream = self.rfile
                deadline = time.monotonic() + MANAGEMENT_DRAIN_DEADLINE_S
                remaining = min(length, MANAGEMENT_DRAIN_CAP)
                reader = getattr(stream, "read1", None) or stream.read
                while remaining:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    if connection is not None:
                        connection.settimeout(left)
                    chunk = reader(min(8192, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                self.close_connection = True
                raise ApiError(413, "請求內容為空或過大")
            raw = self.rfile.read(length)
        except OSError:
            self.close_connection = True
            if oversized:
                raise ApiError(413, "請求內容為空或過大") from None
            raw = b""
        finally:
            if connection is not None:
                try:
                    connection.settimeout(old_timeout)
                except OSError:
                    pass
        if len(raw) != length:
            raise ApiError(400, "請求內容長度不足")
        return BytesIO(raw)

    def _check_token(self):
        tok = self.headers.get(TOKEN_HEADER) or ""
        if not hmac.compare_digest(tok.encode(), self.server.token.encode()):
            raise ApiError(403, "頁面已過期或請求不是從本頁面發出的，請刷新頁面後再試")

    def _selector_stability(self, q: dict) -> dict:
        """策略穩定度排序（只讀）；all=1 含未通過第一輪者；k 為 1..10；結果快取 60 秒。"""
        raw_k = q.get("k", "3")
        try:
            k = int(raw_k)
        except (TypeError, ValueError):
            raise ApiError(400, "k 必須是 1 到 10 的整數") from None
        if not 1 <= k <= 10:
            raise ApiError(400, "k 必須是 1 到 10 的整數")
        include_failed = str(q.get("all", "")).lower() in ("1", "true", "yes")
        symbol = q.get("symbol", "").upper() or None
        if symbol and not re.fullmatch(r"[A-Z0-9._-]{1,32}", symbol):
            raise ApiError(400, "品種代號格式錯誤")
        key = (include_failed, k, symbol)
        cache = self.server.__dict__.setdefault("_stability_cache", {})
        hit = cache.get(key)
        now = time.monotonic()
        if hit and now - hit[0] < 60:
            return hit[1]
        from ..selector.stability import report
        try:
            data = report(self.server.app.strategies_dir, include_failed=include_failed, k=k, symbol=symbol)
        except ValueError as exc:
            raise ApiError(422, str(exc)) from exc
        if symbol and symbol not in data["symbols"]:
            raise ApiError(400, "找不到該品種的篩選記錄")
        cache[key] = (now, data)
        return data

    def _console(self, method: str, path: str, q: dict | None = None):
        """後台控制台：全部只讀，只有「重新計算數據質量統計」是 POST（要令牌、只讀數據、結果寫不入庫的緩存）。"""
        if path == "/api/regime/status" and method == "GET":
            from .regime_api_versions import status as regime_status
            return regime_status(strategies_dir=self.server.app.strategies_dir,
                                 version=(q or {}).get("version", "default"))
        if path == "/api/selector/stability" and method == "GET":
            return 200, self._selector_stability(q or {})
        con = self.server.console
        if con is None:
            raise ApiError(404, "沒有這個接口")
        if method == "GET" and path.startswith("/api/operations/service-log/"):
            from .service_logs import service_logs
            return 200, service_logs(self.server.app.strategies_dir.parent,
                                     path.removeprefix("/api/operations/service-log/"))
        if method == "POST" and path == "/api/operations/assistant":
            from .core_assistant import reply
            self._check_token()
            return 200, reply(self, self._read_json(32768))
        if path == "/api/operations/shadow-guard":
            monitor = self.server.portfolio_monitor
            if monitor is None:
                raise ApiError(503, "組合模擬監測尚未啟動")
            if method == "GET":
                return 200, monitor.snapshot
            self._check_token()
            body = self._read_json(1024)
            if not isinstance(body, dict) or set(body) != {"mode", "revision"}:
                raise ApiError(400, "請指定影子模擬模式與目前版本")
            from ..risk.service import PortfolioUnavailable
            try:
                return 200, monitor.change(body["mode"], body["revision"])
            except PortfolioUnavailable as exc:
                raise ApiError(503, str(exc)) from None
            except ValueError as exc:
                raise ApiError(409, str(exc)) from None
        if path == "/api/operations" and method == "GET":
            snapshot_fn = self.server.operations_snapshot
            if snapshot_fn is None:
                try:
                    from functools import partial
                    from ..operations.manager_snapshot import operations_snapshot
                    # 本進程就是控制台：正在回應這個請求即證明它就緒，不再回打自己的 /api/status
                    snapshot_fn = partial(operations_snapshot, serving_console=True)
                except ImportError:
                    raise ApiError(503, "受控作業狀態尚未啟用") from None
            # Exactly one shared manager read. Batch state is read locally and
            # appended without a loopback HTTP request or a second launchd probe.
            snapshot = snapshot_fn()
            if not isinstance(snapshot, dict):
                raise ApiError(503, "受控作業狀態格式錯誤")
            batches = self.server.batch_manager
            snapshot = dict(snapshot)
            monitor = getattr(self.server, "portfolio_monitor", None)
            if monitor is not None:
                snapshot["shadow_portfolio"] = monitor.snapshot
            snapshot["batches"] = batches.listing() if batches is not None else {"batches": []}
            # 與菜單欄同一套中文標籤與暫停原因（控制台計劃 P1-2）
            try:
                from ..operations.manager_snapshot import _batch_detail, _batch_labels, attach_pause_reasons
                attach_pause_reasons(snapshot["batches"].get("batches") or [])
                for row in snapshot["batches"].get("batches") or []:
                    _batch_labels(row)
                    row["status_detail"] = _batch_detail(row)
            except Exception:  # noqa: BLE001 - 標籤失敗不影響原始狀態
                pass
            # 資料補齊逐步判讀與菜單欄共用（控制台計劃 P2-4）：例如「N 分鐘券商無報價，已記錄」算完成
            try:
                from ..operations.manager_snapshot import _pull_steps
                snapshot["pull_judged"] = {row["id"]: row for row in _pull_steps(snapshot.get("pull") or {}) if row.get("id")}
            except Exception:  # noqa: BLE001 - 判讀失敗時頁面退回原始狀態
                snapshot["pull_judged"] = {}
            scheduler = getattr(self.server, "batch_scheduler", None)
            research = getattr(self.server, "research", None)
            if research is not None:
                snapshot["batch_scheduler"] = research.snapshot().get("batches") or {"running": False}
            else:
                snapshot["batch_scheduler"] = scheduler.status() if scheduler is not None else {"running": False}
            return 200, snapshot
        if path == "/api/batches" and method == "GET":
            if self.server.batch_manager is None:
                raise ApiError(503, "批次管理尚未啟用")
            return 200, self.server.batch_manager.listing()
        match = re.fullmatch(r"/api/batches/([A-Za-z0-9][A-Za-z0-9_.:-]{0,159})", path)
        if match and method == "GET":
            if self.server.batch_manager is None:
                raise ApiError(503, "批次管理尚未啟用")
            return 200, self.server.batch_manager.detail(match.group(1))
        match = BATCH_REVIEW_PATH.fullmatch(path)
        if match and method == "POST":
            self._check_token()
            if self.server.batch_manager is None:
                raise ApiError(503, "批次管理尚未啟用")
            body = self._read_json(4096)
            if not isinstance(body, dict) or set(body) - {"review_id"}:
                raise ApiError(400, "覆核請求格式不符")
            try:
                manager = self.server.batch_manager
                review = manager.review_first_round if match.group(2) == "first-round-review" else manager.review_ledgers
                return 200, review(match.group(1), body.get("review_id"))
            except (ValueError, RuntimeError) as exc:
                raise ApiError(409, str(exc)) from None
        match = BATCH_CONTROL_PATH.fullmatch(path)
        if match and method == "POST":
            if self.server.batch_manager is None:
                raise ApiError(503, "批次管理尚未啟用")
            self._check_token()
            body = self._read_json(4096)
            if not isinstance(body, dict):
                raise ApiError(400, "請求格式不對")
            try:
                # Pause/cancel are safe during quiesce and have historically run
                # without a work lease. Other controls lease only after preflight.
                if self._safe_during_quiesce(path):
                    result = self.server.batch_manager.control(match.group(1), match.group(2), body)
                else:
                    admission_context_factory = lambda: self.server.admission_gate.work_lease(
                        f"http:{path}")
                    result = self.server.batch_manager.control(
                        match.group(1), match.group(2), body,
                        admission_context_factory=admission_context_factory)
            except (ValueError, RuntimeError) as exc:
                raise ApiError(409, str(exc)) from None
            if result.get("ok") is False:
                return 409, {**result, "error": result["message"]}
            return 202, result
        if path in INDEPENDENT_OPERATIONS_POSTS and method == "POST":
            body = self._read_json(4096, allow_empty=True)
            if not isinstance(body, dict) or body:
                raise ApiError(400, "管理操作只接受空 JSON 物件")
            self._check_token()
            if path == "/api/operations/recovery/ack":
                from ..operations.lifecycle import acknowledge_notice
                value = acknowledge_notice()
                return 200, {"ok": True, "acknowledged_at_utc": value.get("acknowledged_at_utc")}
            # 一鍵連線測試：唯讀探測（TLS 握手、Tailscale 狀態、工作站 SSH ping），約 5–20 秒
            from ..data.config import settings as _settings
            from ..operations.connectivity import run as _connectivity
            return 200, _connectivity(_settings())
        if path == "/api/operations/pull" and method == "POST":
            self._check_token()
            body = self._read_json(4096)
            if not isinstance(body, dict) or body:
                raise ApiError(400, "pull 請求只接受空 JSON 物件")
            pull_fn = self.server.operations_pull
            if pull_fn is None:
                try:
                    from ..operations.cot_pull import request_pull as pull_fn
                except ImportError:
                    raise ApiError(503, "行情補齊協調器尚未啟用") from None
            return 202, pull_fn(requested_by="console")
        if path in ("/api/operations/quiesce", "/api/operations/quiesce/release") and method == "POST":
            self._check_token()
            body = self._read_json(4096)
            if not isinstance(body, dict):
                raise ApiError(400, "請求格式不對")
            is_quiesce = path == "/api/operations/quiesce"
            if is_quiesce:
                callback = self.server.operations_quiesce
                if callback is None:
                    raise ApiError(503, "作業生命週期控制尚未啟用")
                with self.server._admission_lock:
                    if self.server._admission_closed:
                        token = self.server._quiesce_token
                        if body.get("token") != token:
                            raise ApiError(409, "已有另一個停止操作持有 quiesce token")
                    else:
                        token = body.get("token") or secrets.token_urlsafe(32)
                        if (not isinstance(token, str) or len(token) < 32
                                or not re.fullmatch(r"[A-Za-z0-9_-]+", token)):
                            raise ApiError(400, "quiesce token 格式無效")
                        self.server._quiesce_token = token
                        self.server._admission_closed = True
                # Do not hold the HTTP admission mutex while draining: an
                # already admitted native tick may need a POST back into this
                # server before it releases its cross-process work lease.
                try:
                    gate_result = self.server.admission_gate.close(
                        token, timeout=float(body.get("timeout_seconds", 30)))
                    result = callback({**body, "token": token})
                except (ValueError, RuntimeError) as exc:
                    return 409, {"ok": False, "token": token, "state": "draining",
                                 "error": str(exc), "snapshot": self.server.admission_gate.status()}
                return 202, {"ok": True, "token": token, "state": "quiesced",
                             "snapshot": {"admission": gate_result, "operations": result}}
            token = body.get("token")
            with self.server._admission_lock:
                if not self.server._admission_closed or not token or token != self.server._quiesce_token:
                    raise ApiError(409, "quiesce token 不存在或已過期")
                callback = self.server.operations_release
                if callback is None:
                    raise ApiError(503, "作業生命週期控制尚未啟用")
                try:
                    try:
                        result = callback(body)
                    except RuntimeError as exc:
                        # A drain can time out before the scheduler callback
                        # has persisted its pause ownership record. In that
                        # case this server token still owns the closed gate;
                        # permit manager rollback without resuming any plan.
                        if "does not own the saved batch pause" not in str(exc):
                            raise
                        result = {"released": True, "resumed_owned_plan": False,
                                  "note": "drain did not acquire a plan pause"}
                    gate_result = self.server.admission_gate.release(token)
                except (ValueError, RuntimeError) as exc:
                    raise ApiError(409, str(exc)) from None
                self.server._admission_closed = False
                self.server._quiesce_token = None
                if not getattr(self.server, "research", None) and self.server.screen_jobs.auto_enabled:
                    self.server._workstation_wake.set()
                # Independent queues also observe the durable gate directly.
                for queue in (getattr(self.server, "optimizer", None), self.server.screen_jobs, self.server.gen):
                    wake = getattr(queue, "admission_released", None)
                    if wake is not None:
                        wake()
                return 202, {"ok": True, "state": "released", "snapshot": result,
                             "admission": gate_result}
        if method == "POST":
            m = re.fullmatch(r"/api/strategies/" + GEN_CODE_RE + r"/freeze", path)
            if m:
                from ..genflow import state as gen_state
                from ..stratgen.freeze import FreezeRefused, freeze
                self._check_token()
                body = self._read_json(4096)
                if not isinstance(body, dict):
                    raise ApiError(400, "請求格式不對")
                raw_dir = self.server.app.strategies_dir / m.group(1)
                if raw_dir.is_symlink():
                    raise ApiError(400, "策略目錄不能是符號鏈結")
                d = con.strategy_dir(m.group(1))
                if (d / gen_state.STATE_NAME).exists() or (d / gen_state.STATE_NAME).is_symlink():
                    raise ApiError(409, "生成任務請使用策略生成頁面的凍結操作")
                if any((d / n).is_symlink() for n in ("規則單.md", "strategy.py", "凍結.json", "校驗記錄.json")):
                    raise ApiError(400, "策略凍結相關文件不能是符號鏈結")
                try:
                    with gen_state.lock_for(d):
                        if (d / gen_state.STATE_NAME).exists() or (d / gen_state.STATE_NAME).is_symlink():
                            raise ApiError(409, "生成任務請使用策略生成頁面的凍結操作")
                        return 200, {"ok": True, "freeze": freeze(d)}
                except FreezeRefused as e:
                    raise ApiError(409, "；".join(e.args[0])) from None
                except (OSError, ValueError) as e:
                    raise ApiError(400, str(e)) from None
            if path == "/api/data/tracking":
                self._check_token()
                body = self._read_json(1024)
                if not isinstance(body, dict) or set(body) != {"symbol", "enabled"}:
                    raise ApiError(400, "請提供品種和更新開關")
                try:
                    return 200, con.set_history_tracking(body["symbol"], body["enabled"])
                except ValueError as exc:
                    raise ApiError(400, "無效品種或更新設定") from exc
            if path == "/api/live/collection":
                self._check_token()
                body = self._read_json(2048)
                if not isinstance(body, dict):
                    raise ApiError(400, "請求格式不對")
                allowed = {"symbol", "enabled", "broker_symbol", "disable_history"}
                if not body or set(body) - allowed or "symbol" not in body:
                    raise ApiError(400, "請提供品種和採集設定")
                if "enabled" not in body and "broker_symbol" not in body:
                    raise ApiError(400, "請提供 enabled 或 broker_symbol")
                disable_history = body.get("disable_history", False)
                if type(disable_history) is not bool:
                    raise ApiError(400, "disable_history 須為布林值")
                try:
                    return 200, con.set_live_collection(
                        body["symbol"],
                        enabled=body.get("enabled"),
                        broker_symbol=body.get("broker_symbol"),
                        disable_history=disable_history,
                    )
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from exc
            if path != "/api/data/quality":
                raise ApiError(405, "不支持的請求")
            self._check_token()
            body = self._read_json(4096)
            if not isinstance(body, dict):
                raise ApiError(400, "請求格式不對")
            return con.quality_trigger()
        if path == "/api/status":
            status, result = con.status()
            research = getattr(self.server, "research", None)
            if research is not None:
                view = research.snapshot()
                result["research_service"] = {k: view.get(k) for k in ("state", "detail", "available", "updated_at")}
                if not view["available"]:
                    return status, result
                tasks, tune = view["listing"], view["tune"]
            else:
                tasks, tune = self.server.screen_jobs.listing(), self.server.optimizer.summary()
            return status, {**result, "screen": {**tasks["summary"], "active": [
                job for job in tasks["jobs"] if job["state"] in ("queued", "running")
            ]}, "tune": tune}
        if path == "/api/overview":
            from .feed_provenance import market_report
            status, result = con.overview()
            return status, {**result, "offnetwork": self.server.offnetwork_visibility(),
                            "market_feed": market_report(self.server, result["live"])}
        if path == "/api/data":
            from .feed_provenance import data_report
            status, result = con.data()
            return status, {**result, **data_report(self.server)}
        if path == "/api/data/recent":
            self._check_token()
            return con.recent_quotes(q or {})
        if path == "/api/data/quality":
            return con.quality_status()
        if path == "/api/system":
            return con.system()
        if path == "/api/live":
            from .feed_provenance import market_report
            status, result = con.live()
            return status, {**result, "market_feed": market_report(self.server, result)}
        if path == "/api/live/bars":
            return con.live_bars(q or {})
        if path == "/api/live/collection":
            return 200, con.live_collection()
        if path == "/api/strategies":
            from .strategy_focus import attach
            view = (q or {}).get("view")
            if view == "focus":
                # The four-column list uses neither run summaries nor lint results. Keep
                # omitted values out of this response so they cannot be mistaken for zero.
                status, data = con.strategies(runs=[], lint_mode="skip")
                attach(self.server, data["strategies"])
                return status, {"strategies": [
                    {**{k: row.get(k) for k in ("code", "name", "symbol", "timeframe", "focus")},
                     "regenerated_from": (row.get("gen") or {}).get("regenerated_from")}
                    for row in data["strategies"]
                ]}
            status, data = con.strategies(lint_mode="cached") if view == "preview" else con.strategies()
            attach(self.server, data["strategies"])
            return status, data
        m = re.fullmatch(r"/api/strategies/" + GEN_CODE_RE, path)
        if m:
            from .strategy_focus import attach
            status, row = con.strategy_detail(m.group(1))
            attach(self.server, [row])
            return status, row
        m = re.fullmatch(r"/api/strategies/" + GEN_CODE_RE + r"/samples/([^/]{1,200})", path)
        if m:
            return con.sample_report(m.group(1), m.group(2))
        if path.startswith("/api/strategies/"):
            raise ApiError(400, "策略代號格式不對")
        raise ApiError(404, "沒有這個接口")

    def _gen(self, method: str, path: str):
        if self.server.gen is None:
            raise ApiError(404, "策略生成沒有啟用")
        status, data = _generation_request(self, method, path)
        if method == "GET" and path == "/api/gen" and status == 200 and isinstance(data.get("tasks"), list):
            from .projection_pages import generation_list_rows
            data = {**data, "tasks": generation_list_rows(data["tasks"], time.time())}
        if method == "GET" and (match := re.fullmatch(r"/api/gen/" + GEN_CODE_RE, path)):
            if data.get("state") == "frozen" and data.get("code") == match[1]:
                from .strategy_focus import generation_progress
                data = {**data, "formal_progress": generation_progress(self.server, data)}
        return status, data

    def _attach_plan_pause_reason(self, status):
        """轉換計劃暫停時附上所屬批次的暫停原因（與菜單欄、系統頁同一來源，控制台計劃 P1-2）。"""
        plan = (status or {}).get("plan") if isinstance(status, dict) else None
        manager = getattr(self.server, "batch_manager", None)
        if not isinstance(plan, dict) or plan.get("state") != "paused" or manager is None:
            return
        try:
            from ..operations.manager_snapshot import _batch_detail, _batch_labels, attach_pause_reasons
            for row in attach_pause_reasons(manager.listing().get("batches") or []):
                if plan.get("id") in ((row.get("active") or {}).get("plan_id"), (row.get("native_plan") or {}).get("id")):
                    _batch_labels(row)
                    _batch_detail(row)
                    plan["batch"] = row.get("short_name") or row.get("id")
                    plan["pause_reason_label"] = row.get("pause_reason_label")
                    return
        except Exception:  # noqa: BLE001 - 只是補充說明
            return

    def _inbox(self, method: str, path: str, q: dict):
        if self.server.inbox is None:
            raise ApiError(404, "收件庫沒有啟用")
        code, result = _generation_request(self, method, path, q.get("key"))
        if method == "GET" and path == "/api/inbox/plan":
            self._attach_plan_pause_reason(result)
        return code, result

    def _external_intake(self, method: str, path: str):
        from ..data import config
        from ..external.capabilities import capability_catalog
        from ..external.intake import ExternalIntake, IntakeError

        if method == "GET" and path == EXTERNAL_INTAKE_PATH + "/capabilities":
            return 200, capability_catalog()
        if method == "POST":
            if path != EXTERNAL_INTAKE_PATH:
                raise ApiError(404, "沒有這個外部產物接口")
            self._check_token()
        elif method != "GET":
            raise ApiError(405, "不支持的請求")

        gen = getattr(self.server, "gen", None)
        if gen is None:
            from ..genflow.flow import GenConfig
            cfg = GenConfig.from_settings(config.settings().get("gen"))
        else:
            cfg = gen.cfg
        max_kb, max_files = int(cfg.upload_max_kb), int(cfg.upload_max_files)
        max_file_bytes = max_kb * 1024
        root = getattr(self.server, "external_intake_root", None) or config.ROOT
        app = getattr(self.server, "app", None)
        intake = ExternalIntake(root, max_files=max_files, max_file_bytes=max_file_bytes,
                                segments=getattr(app, "segments", None))

        try:
            if method == "POST":
                body = self._read_json(max_file_bytes * max_files * 2 + 65_536)
                return 200, intake.ingest(body)
            if path == EXTERNAL_INTAKE_PATH:
                return 200, {"records": intake.list_records(), "upload_max_kb": max_kb, "upload_max_files": max_files}
            record_id = path.removeprefix(EXTERNAL_INTAKE_PATH + "/")
            detail = intake.get_record(record_id)
        except IntakeError as e:
            return e.status, {"error": str(e), "code": e.code}
        if detail is None:
            raise ApiError(404, "找不到這筆外部收件")
        return 200, detail

    def _api(self, method: str, path: str, q: dict):
        from .research_service import research_route
        if research_route(path) and getattr(self.server, "research", None) is not None:
            try:
                return self.server.research.forward(self, method, path)
            except ApiError as exc:
                if method != "GET" or path != "/api/screen" or exc.status != 503:
                    raise
                status, data = api.screen_list(self.server.app)
                return status, {**data, "research_unavailable": exc.message}
        if method == "GET" and path == "/api/diag/state":
            self._check_token()
            from .state_overview import overview
            return 200, overview(self.server)
        if method == "GET" and path == "/api/diag/auto-real-preview":
            self._check_token()
            from ..live.auto_preview import latest_report
            return 200, latest_report(self.server.app.data_dir)
        if method == "GET" and path == "/api/diag/shadow-placement":
            self._check_token()
            from ..shadow.placement_store import view as placement_view
            return 200, placement_view(self.server.app.runs_dir)
        if method == "GET" and path == "/api/diag/selector-rotation":
            self._check_token()
            from ..selector.rotation import query
            from ..shadow.readonly import LedgerReadError
            from .feed_provenance import shadow_directory
            try:
                return 200, query(shadow_directory(self.server), q)
            except LedgerReadError as exc:
                raise ApiError(503, str(exc)) from exc
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc
        if method == "GET" and path == "/api/diag/shadow-overlap":
            self._check_token()
            from .shadow_overlap import overview
            return 200, overview(self.server, q)
        if method == "GET" and path == "/api/diag/threads":
            # 進程內診斷：逐執行緒 CPU 與堆疊取樣（只讀，需頁面令牌）
            self._check_token()
            from .diag import sample
            try:
                return 200, sample(float(q.get("seconds", 20)), float(q.get("interval", 0.02)))
            except ValueError:
                raise ApiError(400, "seconds/interval 須為數字") from None
        if path == EXTERNAL_VALIDATION_PATH or path.startswith(EXTERNAL_VALIDATION_PATH + "/"):
            from .external_validation import get_validation, list_validations, preview, validate
            if method == "POST":
                if path == EXTERNAL_VALIDATION_PATH + "/preview":
                    self._check_token()
                    try:
                        payload = self._read_json(5 * 1024 * 1024)
                        return 200, preview(self.server, payload)
                    except ValueError as exc:
                        raise ApiError(400, str(exc)) from None
                    except (OSError, RuntimeError) as exc:
                        raise ApiError(422, f"外部策略預覽無法完成：{exc}") from None
                if path != EXTERNAL_VALIDATION_PATH:
                    raise ApiError(404, "找不到外部策略驗證接口")
                self._check_token()
                try:
                    payload = self._read_json(512 * 1024)
                    return 200, validate(self.server, payload)
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from None
                except (OSError, RuntimeError) as exc:
                    raise ApiError(422, f"外部策略驗證無法完成：{exc}") from None
            if method != "GET":
                raise ApiError(405, "外部策略驗證只支援讀取與 POST")
            if path == EXTERNAL_VALIDATION_PATH:
                return 200, {"validations": list_validations(self.server)}
            if path == EXTERNAL_VALIDATION_PATH + "/fx-next-engine":
                from .external_validation import engine_status
                return 200, engine_status(self.server)
            record_id = path.removeprefix(EXTERNAL_VALIDATION_PATH + "/")
            record = get_validation(self.server, record_id)
            if record is None:
                raise ApiError(404, "找不到這次外部策略驗證")
            return 200, record
        if path == SPREAD_REPORTS_PATH:
            if method != "GET":
                raise ApiError(405, "點差報告頁面只接受讀取請求")
            from .spread_view import spread_reports
            return spread_reports()
        if Handler._is_live_mount(path):
            return self._live_mounts(method, path, q)
        if Handler._is_packages(path):
            return self._packages(method, path)
        if self._is_risk(path):
            if method != "GET":
                raise ApiError(405, "風控頁面只接受讀取請求")
            from .risk_view import risk_account, risk_compare_reports
            if path == RISK_COMPARE_REPORTS_PATH:
                return risk_compare_reports()
            monitor = getattr(getattr(self, "server", None), "portfolio_monitor", None)
            if monitor is not None and monitor.config_error:
                raise ApiError(503, monitor.config_error)
            page = q.get("page", "1")
            page_size = q.get("page_size", "25")
            if path == RISK_PATH:
                if (not page.isascii() or not page.isdigit() or not page_size.isascii() or not page_size.isdigit()
                        or len(page) > 9 or len(page_size) > 3
                        or not 1 <= int(page) <= 10**8 or not 1 <= int(page_size) <= 100):
                    raise ApiError(400, "頁碼或每頁筆數格式不對")
                return risk_account(page=int(page), page_size=int(page_size))
            match = re.fullmatch(re.escape(RISK_PATH) + r"/decision/([A-Za-z0-9_.:-]{1,160})", path)
            if not match:
                raise ApiError(404, "找不到這筆風控決策")
            return risk_account(decision_id=match.group(1))
        if self._is_projection(path):
            if method != "GET":
                raise ApiError(405, "控制台投影只接受讀取請求")
            from .projection import get_projection
            page = path.removeprefix(PROJECTION_PATH + "/")
            status, result = get_projection(self.server.app, page, server=self.server)
            if page == "shadow" and status == 200:
                from .feed_provenance import market_report
                result["market_feed"] = market_report(self.server)
            return status, result
        if path == "/api/screen/_diagnose":
            if method != "GET":
                raise ApiError(405, "落選原因僅供查閱")
            self._check_token()
            from ..screen.diagnose import diagnose
            return 200, diagnose(self.server.app.strategies_dir, self.server.app.runs_dir)
        app, jobs = self.server.app, self.server.jobs
        tuning = FORMAL_TUNING_PATH.fullmatch(path)
        if tuning:
            if method == "GET":
                return 200, self.server.formal_tuning.detail(tuning.group(1))
            if method == "POST":
                self._check_token()
                return 200, self.server.formal_tuning.review(tuning.group(1), self._read_json(32768))
            raise ApiError(405, "不支持的請求")
        if path == "/api/screen/cache":
            if method == "GET":
                return 200, self.server.market_prewarm.listing()
            if method == "POST":
                self._check_token()
                return 202, self.server.market_prewarm.submit(self._read_json(8192))
            raise ApiError(405, "不支持的請求")
        if path == "/api/screen/auto-dispatch":
            if method == "GET":
                return 200, self.server.auto_screen_status()
            if method != "POST":
                raise ApiError(405, "不支持的請求")
            self._check_token()
            body = self._read_json(1024)
            if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                raise ApiError(400, "請指定開啟或關閉自動派單")
            return 200, self.server.set_auto_screen(body["enabled"])
        if path == "/api/screen/jobs":
            if method == "GET":
                return 200, self._screen_jobs()
            if method == "POST":
                self._check_token()
                body = self._read_json(8192)
                if (not isinstance(body, dict) or "items" not in body or set(body) - {"items", "worker", "only_new"}
                        or type(body.get("only_new", False)) is not bool):
                    raise ApiError(400, "請提供要篩選的策略列表")
                return 202, self.server.screen_jobs.submit_batch(body["items"], body.get("worker", "auto"),
                                                                 only_new=body.get("only_new", False))
            raise ApiError(405, "不支持的請求")
        screen_cancel = re.fullmatch(r"/api/screen/jobs/([0-9a-f]{12})/cancel", path)
        if screen_cancel:
            if method != "POST":
                raise ApiError(405, "不支持的請求")
            self._check_token()
            if not isinstance(self._read_json(1024), dict):
                raise ApiError(400, "請求格式不對")
            return 200, self.server.screen_jobs.cancel(screen_cancel.group(1))
        legacy_review = LEGACY_REVIEW_PATH.fullmatch(path)
        if legacy_review:
            from ..screen.legacy_review import LegacyReviewError, apply_legacy, inspect_legacy
            if method == "POST":
                self._check_token()
            directory = app.strategies_dir / legacy_review.group(1)
            if directory.is_symlink():
                raise ApiError(400, "策略目錄不能是符號鏈結")
            if not directory.is_dir():
                raise ApiError(404, "找不到這個策略")
            try:
                if method == "GET":
                    return 200, inspect_legacy(directory)
                if method != "POST":
                    raise ApiError(405, "不支持的請求")
                body = self._read_json(8192)
                if (not isinstance(body, dict) or set(body) - {"action", "revision", "note"}
                        or not isinstance(body.get("action"), str)
                        or body["action"] not in {"qualify", "defer", "review", "close_review", "reopen", "preserve"}
                        or not isinstance(body.get("revision"), str) or not re.fullmatch(r"[0-9a-f]{64}", body["revision"])
                        or not isinstance(body.get("note", ""), str)):
                    raise ApiError(400, "請提供畫面上的處理動作及證據版本")
                note = body.get("note", "").strip()
                if len(note) > 500:
                    raise ApiError(413, "處理備註最多 500 字，請縮短後重試")
                if body["action"] in {"close_review", "reopen"} and not note:
                    raise ApiError(400, "請填寫複核結論或重開原因")
                return 200, apply_legacy(directory, body["action"], body["revision"], note=note)
            except LegacyReviewError as exc:
                raise ApiError(409, str(exc)) from None
            except OSError:
                raise ApiError(503, "暫時無法讀寫舊版處理紀錄，請重新讀取證據後重試") from None
        screen_job = re.fullmatch(r"/api/screen/" + GEN_CODE_RE + r"/job", path)
        if screen_job:
            code = screen_job.group(1)
            if method == "GET":
                # The dispatch selector needs current choices, not every strategy and
                # the rule snapshots of all prior attempts in /api/screen/jobs.
                detail = self._screen_job_detail(code)
                fields = ("id", "label", "state", "enabled", "available")
                choices = [{**{k: row.get(k) for k in fields},
                            "low_memory": (row.get("admission") or {}).get("ok") is False}
                           for row in self.server.screen_jobs.workers()]
                return 200, {**detail, "workers": choices}
            if method == "POST":
                self._check_token()
                body = self._read_json(4096)
                if not isinstance(body, dict) or "version" not in body or set(body) - {"version", "worker", "retry_of"}:
                    raise ApiError(400, "請提供當前凍結版本")
                if "retry_of" in body and (not isinstance(body["retry_of"], str)
                                           or not re.fullmatch(r"[0-9a-f]{12}", body["retry_of"])):
                    raise ApiError(400, "原篩選任務編號格式不符")
                return 202, self.server.screen_jobs.submit(code, body["version"], body.get("worker", "auto"),
                                                           retry_of=body.get("retry_of"))
            raise ApiError(405, "不支持的請求")
        promotion = RESEARCH_PROMOTION_PATH.fullmatch(path)
        if promotion:
            code, batch_id = promotion.groups()
            if method == "GET":
                return 200, self.server.formal_tuning.promotions.get(code, batch_id)
            if method == "POST":
                self._check_token()
                return 202, self.server.formal_tuning.promotions.submit(code, batch_id, self._read_json(2048))
            raise ApiError(405, "不支持的請求")
        retry_failed = re.fullmatch(r"/api/optimize/" + GEN_CODE_RE + r"/([0-9a-f]{12})/retry-failed", path)
        if retry_failed:
            if method != "POST":
                raise ApiError(405, "不支持的請求")
            self._check_token()
            body = self._read_json(1024)
            if not isinstance(body, dict) or set(body) != {"client_ref"} or not isinstance(body["client_ref"], str):
                raise ApiError(400, "請提供調優批次的收據編號")
            code, batch_id = retry_failed.groups()
            # 只重試暫時失敗（記憶體不足、遠端中斷）的候選；違反契約的批次不重試。
            result = self.server.optimizer.retry_failed_cases(code, batch_id, body["client_ref"])
            if result is None:
                raise ApiError(409, "這個批次沒有可重試的暫時失敗候選")
            return 202, result
        opt = re.fullmatch(r"/api/optimize/" + GEN_CODE_RE + r"(?:/([0-9a-f]{12}))?", path)
        if opt:
            code, batch_id = opt.groups()
            if method == "GET":
                if batch_id:
                    batch = self.server.optimizer.get(code, batch_id)
                    for case in batch.get("cases", []):
                        run_id = case.get("run_id")
                        if not run_id:
                            case["run_available"], case["run_missing_reason"] = False, "尚未產生回測記錄"
                        else:
                            case["run_available"], case["run_missing_reason"] = api.run_availability(self.server.app, run_id)
                    return 200, batch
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
        if path == "/api/shadow/add" and method == "POST":
            self._check_token()
            body = self._read_json(8192)
            required = {"name", "strategy", "source", "version"}
            if not isinstance(body, dict) or set(body) not in (required, required | {"run_id"},
                                                               required | {"run_id", "quote_digits"}):
                raise ApiError(400, "請提供管道代號、策略、行情來源和凍結版本")
            if "quote_digits" in body and (type(body["quote_digits"]) is not int or body["quote_digits"] < 0):
                raise ApiError(400, "請提供畫面核對的報價精度")
            name, strategy, source, version = (body.get(k) for k in ("name", "strategy", "source", "version"))
            from ..shadow.runner import ID_RE, journal_for, journal_root, registration_symbols
            from ..bridge.livestore import SOURCE_RE
            from ..strategies.loader import CODE_RE
            from ..data import config
            if not isinstance(name, str) or not ID_RE.fullmatch(name):
                raise ApiError(400, "管道代號須為 1–48 個小寫英數字、底線或連字號，且以英數字開頭")
            if not isinstance(strategy, str) or not CODE_RE.fullmatch(strategy):
                raise ApiError(400, "策略代號不合法")
            if not isinstance(source, str) or not SOURCE_RE.fullmatch(source):
                raise ApiError(400, "行情來源代號不合法")
            if isinstance(version, bool) or not isinstance(version, int) or version < 1:
                raise ApiError(400, "凍結版本須為正整數")
            cfg = config.settings()
            symbols = registration_symbols()
            if "run_id" in body:
                from .run_shadow import preview
                choice = preview(self.server.app, body["run_id"], cfg, symbols=symbols)
                if choice.get("existing_pipeline"):
                    if (name, strategy, version, source) != (
                            choice["existing_pipeline"], choice["strategy"], choice["version"], choice["source"]):
                        raise ApiError(409, "這筆回測已有其他登記資料，請重新核對。")
                    saved, status = journal_for(journal_root(cfg), name).info()
                    return 200, {"id": name, "config": saved, "status": status, "existing": True}
                if not choice["eligible"]:
                    raise ApiError(409, choice["reason"] + "、".join(choice.get("differences", [])))
                if "quote_digits" in body and body["quote_digits"] != choice["quote_precision"]["digits"]:
                    raise ApiError(409, "核對的報價精度已變更，請重新載入回測。")
                if (strategy, version, name) != (choice["strategy"], choice["version"], choice["name"]):
                    raise ApiError(409, "所選策略或版本與來源回測不同，請重新核對。")
            code_dir = self.server.console.strategy_dir(strategy) if self.server.console else self.server.app.strategies_dir / strategy
            from ..stratgen.freeze import read_freeze
            frozen = read_freeze(code_dir)
            current = (frozen or {}).get("current") if isinstance(frozen, dict) else None
            if not isinstance(current, dict) or current.get("version") != version:
                raise ApiError(409, "策略目前的凍結版本已變更，請刷新後重試")
            try:
                from ..stratgen.sheet import parse
                from ..shadow.enroll import _scan_lock, live_symbol_ok, register_default
                symbol = parse(code_dir / "規則單.md").info_value("品種")
                bridge = self.server.console.bridge_view() if self.server.console else {"sources": []}
                if not live_symbol_ok(bridge, source, symbol):
                    raise ApiError(400, "所選來源目前沒有這個品種的實時行情")
                registration = ({"source_run": body["run_id"], "expected_deps_sha256": choice["deps_sha256"],
                                 "expected_quote_digits": choice["quote_precision"]["digits"]}
                                if "run_id" in body else {})
                root = journal_root(cfg)
                with _scan_lock(root):
                    journal = register_default(root, name, code_dir, source, cfg, symbols,
                                               expected_version=version, **registration)
                saved, status = journal.info()
                return 201, {"id": saved["id"], "config": saved, "status": status}
            except ApiError:
                raise
            except (ValueError, OSError, KeyError) as e:
                raise ApiError(409, str(e)) from None
        if path == "/api/shadow/_auto":
            from ..data.config import settings
            from ..shadow.enroll import view
            from ..shadow.hosts import load_hosts
            from ..shadow.runner import journal_root

            if method == "POST":
                self._check_token()
                if not isinstance(self._read_json(1024), dict):
                    raise ApiError(400, "請求格式不對")
                try:
                    if self.server.research is not None:
                        from ..shadow.enrollment_service import request_scan
                        return 202, request_scan(journal_root(settings()))
                    return 200, self.server.auto_enroll_scan()
                except ValueError as e:
                    raise ApiError(409, str(e)) from None
            if method == "GET":
                cfg = settings()
                try:
                    hosts = load_hosts(cfg)
                except ValueError:
                    hosts = {}
                out = view(journal_root(cfg), cfg, hosts=hosts)
                from ..shadow.enrollment_service import status as enrollment_status
                out.update(enrollment_status(journal_root(cfg)))
                return 200, out
            raise ApiError(405, "不支持的請求")
        if path in ("/api/shadow/workers", "/api/shadow/assign", "/api/shadow/deploy", "/api/shadow/rebalance"):
            from ..data.config import settings
            from ..shadow.assignments import AssignmentConflict, assign, snapshot
            from ..shadow.hosts import load_hosts
            from ..shadow.runner import journal_root

            cfg = settings()
            root, hosts = journal_root(cfg), load_hosts(cfg)
            if path.endswith("/workers") and method == "GET":
                runtime, wheels = self.server.shadow_workers.package(cfg)
                pool = self.server.compute_pool
                assignments, revision = snapshot(root)
                return 200, {"workers": self.server.shadow_workers.list(hosts), "assignments": assignments,
                             "assignment_revision": revision,
                             "deploy_supported": runtime.is_file() and wheels.is_dir(),
                             "pool": pool.snapshot(), "pool_error": pool.config_error}
            if path.endswith("/rebalance") and method == "POST":
                self._check_token()
                body = self._read_json(4096)
                if (not isinstance(body, dict) or not set(body) <= {"apply", "plan_id", "assignment_revision"}
                        or not isinstance(body.get("apply", False), bool)
                        or (body.get("apply") and (not isinstance(body.get("plan_id"), str)
                            or not isinstance(body.get("assignment_revision"), str)))):
                    raise ApiError(400, "請求格式不對")
                return 200, self._rebalance(cfg, root, hosts, apply=body.get("apply", False),
                                            plan_id=body.get("plan_id"),
                                            assignment_revision=body.get("assignment_revision"))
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
                if not isinstance(body, dict) or set(body) != {"pipeline", "worker", "expected_worker"}:
                    raise ApiError(400, "請提供管道、工作站和預期原指派")
                try:
                    return 200, assign(root, hosts, body["pipeline"], body["worker"], body["expected_worker"])
                except ValueError as e:
                    raise ApiError(409 if isinstance(e, AssignmentConflict) else 400, str(e)) from None
            raise ApiError(405, "不支持的請求")
        if method == "GET" and (path == "/api/shadow" or path.startswith("/api/shadow/")):
            from ..shadow.runner import journal_for, journal_root, journals

            root = journal_root()
            if path == "/api/shadow":
                from ..shadow.enroll import annotate
                from .offnetwork import pipeline_is_offline
                rows = [{"config": cfg, "status": state} for cfg, state in (j.info() for j in journals(root))]
                annotated = annotate(rows, root, self.server.app.strategies_dir)
                offline = self.server.offnetwork_visibility()
                from ..data import config as data_config
                from ..shadow.pause_status import load as load_pause
                pause = load_pause(data_config.ROOT)

                def paused(cfg):
                    why = pause["by_pipeline"].get(cfg.get("id"))
                    if why is None:
                        return None
                    return {"summary": pause["summary"], "reason": why, "detail": pause["detail"],
                            "estimate_utc": pause["estimate_utc"]}
                return 200, [{**row, "pause": paused(row.get("config", {})), "offnetwork": pipeline_is_offline(
                    row.get("config", {}), {**offline, "pipeline_status": row.get("status", {})})}
                             for row in annotated]
            try:
                journal = journal_for(root, path.removeprefix("/api/shadow/"))
            except ValueError as e:
                raise ApiError(400, str(e)) from None
            if not journal.path.is_file():
                raise ApiError(404, "找不到影子管道")
            snapshot = journal.read_snapshot()
            from .feed_provenance import evidence_for
            snapshot["source_evidence"] = evidence_for(root, journal.directory.name,
                                                       until=snapshot["status"].get("as_of"))
            offline = self.server.offnetwork_visibility()
            from .offnetwork import pipeline_is_offline
            if pipeline_is_offline(snapshot.get("config", {}),
                                   {**offline, "pipeline_status": snapshot.get("status", {})}):
                snapshot["source_offline"] = {"stopped_at": snapshot.get("status", {}).get("as_of") or offline.get("stopped_at")}
            from ..data import config as data_config
            from ..shadow.pause_status import load as load_pause
            pause = load_pause(data_config.ROOT)
            why = pause["by_pipeline"].get(snapshot.get("config", {}).get("id"))
            snapshot["pause"] = None if why is None else {"summary": pause["summary"], "reason": why,
                "detail": pause["detail"], "estimate_utc": pause["estimate_utc"]}
            return 200, snapshot
        if path == "/api/gen" or path.startswith("/api/gen/"):
            return self._gen(method, path)
        if self._is_external_intake(path):
            return self._external_intake(method, path)
        if path == "/api/inbox" or path.startswith("/api/inbox/"):
            return self._inbox(method, path, q)
        if path in CONSOLE_PATHS or path.startswith("/api/strategies/") or path.startswith("/api/batches/") or path.startswith("/api/operations/"):
            return self._console(method, path, q)
        if method == "GET":
            if path == "/api/meta":
                return api.meta(app)
            if path == "/api/runs":
                return api.list_runs(app)
            if path == "/api/compare":
                return api.compare_runs(app, q.get("ids", ""))
            m = re.fullmatch(r"/api/runs/" + RUN_RE + r"(/trades|/rejects|/orders|/shadow)?", path)
            if m:
                if m.group(2) == "/shadow":
                    # 預覽會載入並執行策略程式：只接受本頁帶令牌的請求。
                    self._check_token()
                    from ..data import config
                    from ..shadow.runner import registration_symbols
                    from .run_shadow import preview
                    return 200, preview(app, m.group(1), config.settings(), symbols=registration_symbols())
                fn = {None: api.run_detail, "/trades": api.run_trades, "/rejects": api.run_rejects,
                      "/orders": api.run_orders}[m.group(2)]
                return fn(app, m.group(1))
            if path.startswith("/api/runs/"):
                raise ApiError(400, "回測編號格式不對")
            if path == "/api/bars":
                return api.bars(app, q)
            if path == "/api/jobs":
                return 200, {"jobs": jobs.list()}
            if path == "/api/screen/_lifecycle":
                from .screen_lifecycle import overview
                return overview(self.server.console, self.server.live_mounts, self.server.packages.ctx)
            if path == "/api/screen":
                status, data = api.screen_list(app)
                self.server.formal_tuning.catalog(data["strategies"])
                return status, data
            m = re.fullmatch(r"/api/screen/([a-z][a-z0-9_]{0,47})/chart", path)
            if m:
                return api.screen_chart(app, m.group(1))
            m = re.fullmatch(r"/api/screen/([a-z][a-z0-9_]{0,47})", path)
            if m:
                return api.screen_detail(app, m.group(1))
            if path.startswith("/api/screen/"):
                raise ApiError(400, "策略代號格式不對")
            m = re.fullmatch(r"/api/jobs/([0-9a-f]{8})", path)
            if m:
                return 200, jobs.get(m.group(1))
            raise ApiError(404, "沒有這個接口")
        if method == "POST" and path in {"/api/jobs", "/api/jobs/preview"}:
            self._check_token()
            body = self._read_json(65_536)
            if not isinstance(body, dict):
                raise ApiError(400, "請求格式不對")
            if path == "/api/jobs/preview":
                from .jobs import build_rerun_preview
                base_run = body.get("base_run")
                if not isinstance(base_run, str):
                    raise ApiError(400, "請先選擇來源回測")
                return 200, build_rerun_preview(app, base_run, body)
            result = jobs.submit(body, self.headers.get("Idempotency-Key"), require_preview=True)
            replayed = result.get("deduplicated", False)
            return (200 if replayed else 202), result
        raise ApiError(405, "不支持的請求")

    def _live_mounts(self, method: str, path: str, q: dict):
        from ..live.mounts import MountError
        lm = self.server.live_mounts
        try:
            return self._live_mounts_route(lm, method, path, q)
        except MountError as e:                     # 掛載記錄本身讀不出或格式錯：把原因說出來，不吞成泛泛的 500
            raise ApiError(e.status, str(e)) from None

    def _packages(self, method: str, path: str):
        """真倉頁的策略包區塊：GET 總覽；POST 建立草稿／核准並推送／退回上一版（都要令牌）。"""
        from .packages import PACKAGES_PATH
        api = getattr(self.server, "packages", None)
        if api is None:
            raise ApiError(404, "沒有這個接口")
        if method == "GET":
            if path == PACKAGES_PATH:
                return api.overview()
            raise ApiError(404, "沒有這個接口")
        if method != "POST":
            raise ApiError(405, "不支持的請求")
        self._check_token()
        actions = {PACKAGES_PATH + "/draft": api.draft, PACKAGES_PATH + "/approve": api.approve,
                   PACKAGES_PATH + "/rollback": api.rollback}
        fn = actions.get(path)
        if fn is None:
            raise ApiError(404, "沒有這個接口")
        return fn(self._read_json(8192))

    def _live_mounts_route(self, lm, method: str, path: str, q: dict):
        from .live_mounts import ACTION_PATH, MOUNTS_PATH
        if method == "GET":
            if path == MOUNTS_PATH:
                account = q.get("account") or None
                return lm.overview(account)
            m = re.fullmatch(re.escape(MOUNTS_PATH) + r"/strategy/" + GEN_CODE_RE, path)
            if m:
                from .feed_provenance import qualification_view, shadow_directory
                return qualification_view(lm, m.group(1), shadow_directory(self.server))
            raise ApiError(404, "沒有這個接口")
        if method != "POST":
            raise ApiError(405, "不支持的請求")
        self._check_token()
        if path == MOUNTS_PATH + "/mount":
            return lm.mount(self._read_json(4096))
        m = ACTION_PATH.fullmatch(path)
        if m:
            self._read_json(4096, allow_empty=True)
            return lm.action(m.group(1), m.group(2))
        raise ApiError(404, "沒有這個接口")

    def _rebalance(self, cfg, root, hosts, *, apply: bool, plan_id=None, assignment_revision=None) -> dict:
        """Plan (and on confirmation apply) automatic pipeline placement through the compute ledger."""
        from ..shadow.assignments import apply_rebalance, snapshot
        from ..shadow.enroll import auto_settings
        from ..shadow.runner import journals

        try:
            caps = auto_settings(cfg)["max_per_worker"]
        except ValueError:
            caps = {}
        rows = self.server.screen_worker_inventory()

        def plan(ids, assignments):
            result = self.server.compute_pool.plan(ids, assignments, hosts, rows, caps=caps)
            if any(r.get("state") == "checking" for r in rows
                   if hosts.get(r.get("id")) is not None and hosts[r["id"]].enabled):
                result["note"] = "部分工作站仍在檢查中，暫不把管道移到這些工作站"
            return result

        try:
            if apply:
                return {**apply_rebalance(root, hosts, assignment_revision, plan_id, plan), "applied": True}
            assignments, revision = snapshot(root)
            ids = [j.directory.name for j in journals(root)]
            return {**plan(ids, assignments), "assignment_revision": revision, "applied": False}
        except (ValueError, OSError) as e:
            raise ApiError(409, f"指派未變更，請重新預覽：{e}") from None

    def _screen_job_detail(self, code: str, *, snapshot=None, submission=None) -> dict:
        from ..screen.core import submission_snapshot, validation_log_path
        from .screen_jobs import strategy_snapshot

        manager = self.server.screen_jobs
        submission = submission or submission_snapshot()
        name, fz, record, reasons = snapshot or strategy_snapshot(
            self.server.app.strategies_dir, code, validation_log=validation_log_path(), rules=submission["rules"])
        version = fz.get("version")
        job = manager.get(code, version, include_identity=True)
        if manager.active_for(code):
            reasons.append("篩選任務已在排隊或運行")
        record_state = api._record_state(record, fz)
        if job is None:
            job = {"id": None, "state": "done" if record_state == "current" else "idle",
                   "message": "此凍結版本已有篩選記錄" if record_state == "current" else "",
                   **dict.fromkeys(("progress", "progress_detail", "worker_requested", "worker", "worker_label",
                                    "created", "updated", "started", "finished"))}
        tuning = {}
        if snapshot is None:
            try:
                formal = self.server.formal_tuning.detail(code, parameters=False)
                if fz.get("status") == "frozen" or formal.get("retune_in_progress"):
                    tuning["formal_tuning"] = formal
            except ApiError as exc:
                if exc.status != 404:
                    raise
        return {**job, **tuning, "name": name, "code": code, "eligible": not reasons, "reasons": reasons, "version": version,
                "auto_retry_pending": snapshot is None and job["state"] in ("error", "interrupted")
                                      and manager.batch_retry_pending(code, fz, record, reasons, submission),
                "legacy_screen": bool(fz.get("legacy_screen")), "local_screen": bool(fz.get("local_screen")),
                "legacy_disposition": fz.get("legacy_disposition"),
                "recovery": manager.recovery(code, fz, record, reasons, submission),
                "record_state": record_state, "record_version": record.get("version") if record else None,
                "record_sheet_sha256": record.get("sheet_sha256") if record else None,
                "record_code_sha256": record.get("code_sha256") if record else None}

    def _screen_jobs(self) -> dict:
        from ..screen.core import submission_snapshot, validation_log_path
        from ..screen.tune_gate import list_tune_reason_reader
        from .screen_jobs import RECENT, strategy_snapshot

        manager = self.server.screen_jobs
        result = manager.listing()
        strategies, history = [], []
        validation_log = validation_log_path()
        submission = submission_snapshot()
        tune_reason = list_tune_reason_reader()
        for d in api._strategy_dirs(self.server.app):
            try:
                snapshot = strategy_snapshot(self.server.app.strategies_dir, d.name, validation_log=validation_log,
                                             rules=submission["rules"], list_only=True, tune_reason=tune_reason)
                detail = self._screen_job_detail(d.name, snapshot=snapshot, submission=submission)
            except ApiError as exc:
                strategies.append({"code": d.name, "name": d.name, "version": None, "eligible": False,
                                   "reasons": [exc.message], "state": "idle", "record_state": "none"})
                continue
            strategies.append({k: detail[k] for k in ("code", "name", "version", "eligible", "reasons",
                                                       "state", "record_state", "record_version", "legacy_screen",
                                                       "legacy_disposition", "recovery")})
            record = snapshot[2]
            if detail["record_version"] is None or manager.get(d.name, detail["record_version"]):
                continue
            if isinstance(record, dict) and isinstance(record.get("screened_at"), str):
                finished = record["screened_at"]
                jid = "record-" + _fingerprint(f"{d.name}:{record['version']}:{finished}".encode())
                history.append({"id": jid, "code": d.name, "name": record.get("name") or detail["name"],
                                "version": record["version"], "state": "done", "source": "record",
                                "message": "既有篩選記錄", "progress": "完成", "finished": finished, "updated": finished,
                                **dict.fromkeys(("progress_detail", "worker_requested", "worker", "worker_label",
                                                 "created", "started"))})
        active = [job for job in result["jobs"] if job["state"] in ("queued", "running")]
        recent = [job for job in result["jobs"] if job["state"] not in ("queued", "running")]
        result["jobs"] = active + sorted(recent + history, key=lambda row: row["finished"] or "", reverse=True)[:RECENT]
        result["summary"]["done"] += len(history)
        result["summary"]["total"] += len(history)
        from .screen_jobs import with_tuning
        return {**result, "workers": with_tuning(manager.workers(), self.server.optimizer.summary()),
                "strategies": strategies,
                "auto_dispatch": self.server.auto_screen_status()}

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
                symbols=None, registry=None, runner=None, screen_runner=None, env=None, strategies_dir=None, gen=None,
                token: str | None = None, console_opts: dict | None = None, inbox_opts: dict | None = None,
                workstation_checks=False, auto_screen=False, batch_manager=None,
                operations_snapshot=None, operations_pull=None, operations_quiesce=None,
                operations_release=None, external_intake_root: Path | None = None,
                research_client=False, research_owner_fd=None) -> Server:
    from ..data import config
    from ..strategies import LOAD_ERRORS, REGISTRY

    st = config.settings() if segments is None else None
    app = App(runs_dir=runs_dir or config.path("runs_dir"), data_dir=data_dir or config.data_dir(),
              segments=segments if segments is not None else st["segments"],
              symbols=symbols if symbols is not None else config.symbols(),
              registry=registry if registry is not None else REGISTRY,
              load_errors=LOAD_ERRORS if registry is None else {}, strategies_dir=strategies_dir)
    kw = {} if runner is None else {"runner": runner}
    from .research_service import ResearchClient
    research = ResearchClient(app.runs_dir) if research_client else None
    jobs = None if research_client or research_owner_fd is not None else JobManager(app, env=env, **kw)
    from ..genflow.service import GenerationClient
    if gen is None:
        gen = GenerationClient(app.strategies_dir)
    from .console import Console
    console = Console(app, gen=gen, **(console_opts or {}))
    server = Server(port, app, jobs, gen=gen, token=token, console=console, screen_runner=screen_runner,
                    workstation_checks=workstation_checks, auto_screen=auto_screen,
                    batch_manager=batch_manager, operations_snapshot=operations_snapshot,
                    operations_pull=operations_pull, operations_quiesce=operations_quiesce,
                    operations_release=operations_release, external_intake_root=external_intake_root,
                    research=research, research_owner_fd=research_owner_fd, job_options={"env": env, **kw})
    if research_owner_fd is not None:
        server.inbox = gen
        server.optimizer.start()
        return server
    if hasattr(gen, "set_admission_check"):
        # 生成隊列的每一步（AI 呼叫、校驗回測）開始前都要過同一道准入閘門。
        gen.set_admission_check(lambda: _admission_open(server.admission_gate))
    import os

    from ..live.mounts import MountStore
    from .live_mounts import LiveMounts
    # 跟隨本實例的數據目錄：正式控制台 = data/live_mounts；測試傳臨時 data_dir 時不會碰到真的掛載記錄。
    mounts_dir = Path(os.environ.get("FX_LIVE_MOUNTS_DIR") or Path(app.data_dir) / "live_mounts")
    server.live_mounts = LiveMounts(console, MountStore(mounts_dir), root=config.ROOT)
    # 策略包（E3）：與掛載同樣跟隨本實例的數據目錄（data/packages）；資格判斷用掛載頁同一套（隨 server.live_mounts）。
    from ..live.package_cmd import context_from_settings
    from .packages import PackagesApi

    def _judge(code):
        from .live_mounts import judge
        lm = server.live_mounts
        return judge(lm._row(code), lm._pipelines(), lm._tradable())
    server.packages = PackagesApi(context_from_settings(
        config.settings(), data_dir=Path(app.data_dir), judge_fn=_judge,
        tradable_fn=lambda: server.live_mounts._tradable(), mounts_dir=mounts_dir))
    if isinstance(gen, GenerationClient):
        server.inbox = gen
    elif inbox_opts is not None:
        from ..inbox.service import Inbox
        server.inbox = Inbox(gen, admission_gate=server.admission_gate, **inbox_opts)
    if research is None:
        server.optimizer.start()
    return server


def _close_ssh_masters() -> None:
    """Close shared SSH connections kept for short remote calls (best effort).

    Masters left behind by a crash simply expire after ``multiplex_persist_s``.
    """
    try:
        from ..data.config import settings
        from ..shadow.hosts import close_masters, load_hosts

        close_masters(load_hosts(settings()))
    except Exception:  # noqa: BLE001 - shutdown must never fail on this
        pass


def _admission_open(gate) -> bool:
    """Whether new work may start now; unreadable admission state fails closed."""
    try:
        return not gate.status()["closed"]
    except RuntimeError:
        return False


def _active_managed_work(server):
    """Return every unit that must finish before stop.

    Screen jobs and optimizer cases start only through the admission gate, so while a stop
    drains they cannot leave the queue: their queued entries are durable (jobs.json /
    batch.json) and resume after restart. The managed backtest queue is durable as well.
    """
    research = getattr(server, "research", None)
    if research is not None:
        view = research.snapshot()
        if view["available"]:
            return view["active"]
        if view["state"] in ("missing", "stopped"):
            return []
        return [{"kind": "research", "state": "read_error"}]
    rows = []
    try:
        for job in server.screen_jobs.listing().get("jobs", []):
            if job.get("state") == "running":
                rows.append({"kind": "screen", "id": job.get("id"), "code": job.get("code"),
                             "state": job.get("state")})
    except Exception as exc:
        rows.append({"kind": "screen", "state": "read_error", "error": str(exc)[:200]})
    try:
        for job in server.jobs.list():
            # 回測任務的公開欄位是 status（見 web/jobs.py public()），不是 state。
            status = job.get("status")
            if status == "running" or (status == "queued" and not getattr(server, "_headless", False)):
                rows.append({"kind": "backtest", "id": job.get("id"), "state": status})
    except Exception as exc:
        rows.append({"kind": "backtest", "state": "read_error", "error": str(exc)[:200]})
    if getattr(server, "_headless", False):
        from .optimize_remote import pending_remote_reservations
        try:
            rows.extend({"kind": "remote", "worker": worker, "state": "pending"}
                        for worker, _, _ in pending_remote_reservations())
        except (OSError, ValueError):
            rows.append({"kind": "remote", "state": "read_error"})
        rows.extend({"kind": "deployment", "worker": host, "state": "installing"}
                    for host in server.shadow_workers.installing())
        rows.extend({"kind": "prewarm", "state": "syncing"} for job in server.market_prewarm.active_jobs()
                    if job["state"] == "syncing")
    # 生成與收件由獨立服務持鎖，控制台停機不等待也不收回它的工作。
    try:
        optimizer = server.optimizer
        with optimizer.lock:
            batches = list(optimizer._batches())
        for batch in batches:
            for case in batch.get("cases", []):
                if case.get("status") == "running":
                    rows.append({"kind": "optimizer", "id": batch.get("id"),
                        "case_id": case.get("id"), "run_id": case.get("run_id"),
                        "strategy": batch.get("strategy"), "worker": batch.get("worker"),
                        "state": case.get("status")})
    except Exception as exc:
        rows.append({"kind": "optimizer", "state": "read_error", "error": str(exc)[:200]})
    return rows


def configure_batches(srv, *, owner=False):
    from ..data import config
    ROOT = config.ROOT
    from ..operations.batches import BatchOperations, ConsoleBatchScheduler
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import main_batch_coordinator as batch_coordinator

    native_plan = getattr(srv.gen, "native_plan", None)
    native_action = getattr(srv.gen, "native_action", None)

    def resume_guards():
        gen = srv.gen.list() if srv.gen is not None else {}
        if not (gen.get("generation_service") or {}).get("available"):
            return {"development_busy": True, "model_ok": False}
        plan = native_plan() or {}
        own_codes = {row.get("code") for row in plan.get("items", []) if row.get("code")}
        queue = gen.get("queue") or {}
        queued = {c for c in queue.get("queued", []) if c not in own_codes}
        running = set((queue.get("running") or {}).keys()) - own_codes
        jobs_view = srv.screen_jobs.listing()
        screen_busy = {row.get("code") for row in jobs_view.get("jobs", [])
                       if batch_coordinator.is_development_screen(row) and row.get("code") not in own_codes}
        return {"development_busy": bool(queued or running or screen_busy),
                "model_ok": batch_coordinator.model_policy_ok(gen)}

    srv.batch_manager = BatchOperations(repo_root=ROOT, state_root=ROOT / ".cache",
        reports_root=ROOT / "reports", native_plan=native_plan, native_action=native_action,
        quota_reader=batch_coordinator.read_quota, guard_reader=resume_guards)

    srv.batch_scheduler = ConsoleBatchScheduler(srv.batch_manager, srv.admission_gate,
                                               repo_root=ROOT, active_work=lambda: _active_managed_work(srv),
                                               plan_for_resume=getattr(srv.gen, "plan_for_resume", None))
    srv.batch_manager.wake_callback = srv.batch_scheduler.wake
    srv.operations_quiesce = srv.batch_scheduler.quiesce
    srv.operations_release = srv.batch_scheduler.release_quiesce
    if owner:
        from .research_service import batch_request
        batch_coordinator.managed_request = lambda path, body: batch_request(srv, path, body)
        srv.batch_scheduler.start()
    else:
        # HTTP may issue explicit controls and coordinate maintenance. Only the
        # research service owns the durable scheduler and its background loop.
        srv.batch_manager.wake_callback = srv.batch_scheduler.notify_owner


def serve(port: int = DEFAULT_PORT) -> None:
    from ..data import config
    ROOT = config.ROOT

    srv = make_server(port, research_client=True)
    configure_batches(srv)
    from ..risk.service import PortfolioClient
    srv.portfolio_monitor = PortfolioClient(config.settings(), ROOT)

    def _term(*_):                                 # kill / 關終端：與 Ctrl+C 一樣收尾
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _term)
    print(f"分析平台已啟動：http://{HOST}:{srv.server_address[1]}/  （Ctrl+C 停止）", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
