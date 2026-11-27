"""Persistent queue for comparing a frozen strategy on the tuning segment."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from ..backtest.segments import segment_range
from ..backtest.costs import backtest_overrides_mismatch
from ..data.config import settings
from ..data.store import m1_dir
from ..shadow.hosts import load_hosts, probe
from ..stratgen.freeze import freeze_status
from ..stratgen.sheet import param_range, parse
from ..strategies.loader import CODE_RE, StrategyLoadError, load_module
from .api import ApiError, clean
from .jobs import OPTIMIZE_TFS, validate
from .optimize import make_cases
from .optimize_remote import WorkerMemoryError

MAX_CASES = 32
BATCH_RE = re.compile(r"[a-f0-9]{12}")
CLIENT_REF_RE = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
# 篩選口徑（2026-11-23 篩選改進計劃）：固定 screen.lots 手、數據點差、滑點 0，與篩選門 1–2 的基準回測同一口徑；
# 每組另記按 fx.screen.core.metrics 算的點數成績（不複製公式）。美元成績照舊記在 summary。
BASES = ("usd", "screen")
STRATEGY_FILES = ("規則單.md", "strategy.py", "凍結.json")
METRICS = ("n_trades", "net_pnl_usd", "max_drawdown_pct", "expectancy_usd", "win_rate")
WAITING_FOR_WORKER = "等待 Windows 工作站就緒"
WAITING_FOR_ACCEPTANCE = "Windows 工作站暫停接收研究任務"
WAITING_FOR_CAPACITY = "等待工作站空出運算位置（影子運行優先）"


class Optimizer:
    def __init__(self, jobs, *, worker_slots=None):
        from .worker_slots import WorkerSlots

        self.jobs, self.app = jobs, jobs.app
        self.worker_slots = worker_slots if worker_slots is not None else WorkerSlots()
        self.root = self.app.runs_dir / "_optimization"
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = None
        self.active = set()
        self.batch_threads = set()

    def close(self):
        self.stop.set()
        self.wake.set()
        # Stop dispatch first, then give active workers time to cancel their
        # bounded local/remote transports. Never join while holding self.lock.
        current = threading.current_thread()
        dispatch = self.thread
        if dispatch is not None and dispatch is not current:
            dispatch.join(timeout=2)
        with self.lock:
            running = list(self.batch_threads)
        deadline = time.monotonic() + 18
        for thread in running:
            if thread is not current:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        # Batch files are the durable queue. Requeue only interrupted work;
        # completed and failed cases are historical results and stay intact.
        with self.lock:
            if self.root.is_dir():
                for batch in self._batches():
                    changed = False
                    for case in batch.get("cases", []):
                        if case.get("status") == "running":
                            case.update(status="queued", message="平台已停止，任務中斷；重啟後會繼續")
                            changed = True
                    if changed or batch.get("status") == "running":
                        batch.update(status="queued", message="平台已停止，未完成項目已排回隊列")
                        self._write(batch)

    def start(self):
        with self.lock:
            if self.root.is_dir():
                self._ensure_thread()

    def _strategy(self, code):
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            raise ApiError(404, "找不到策略")
        directory = self.app.strategies_dir / code
        if directory.is_symlink() or any((directory / name).is_symlink() for name in STRATEGY_FILES):
            raise ApiError(409, "請選擇具有一般檔案的凍結策略")
        frozen = freeze_status(directory)
        if frozen["status"] != "frozen" or frozen.get("deps_changed"):
            raise ApiError(409, "請先確認策略已凍結且校驗紀錄對應目前版本")
        try:
            sheet = parse(directory / STRATEGY_FILES[0])
            module = load_module(directory)
        except (ValueError, OSError, StrategyLoadError) as exc:
            raise ApiError(400, str(exc)) from None
        base_tf = sheet.info_value("判定週期")
        if base_tf not in OPTIMIZE_TFS:
            raise ApiError(400, "策略的判定週期不支援回測")
        allowed = getattr(module, "TUNING_TIMEFRAMES", ())
        if not isinstance(allowed, (list, tuple)) or any(tf not in OPTIMIZE_TFS for tf in allowed):
            raise ApiError(400, "策略宣告的 TUNING_TIMEFRAMES 無效")
        timeframes = list(dict.fromkeys([base_tf, *allowed]))
        ranges = {p.name: param_range(p) for p in sheet.params}
        params = []
        for name, default in module.DEFAULTS.items():
            if isinstance(default, bool):
                values = list(dict.fromkeys(ranges.get(name) or [default]))
                if not all(type(x) is bool for x in values) or default not in values:
                    raise ApiError(400, f"{name} 的開關選項無效")
                params.append({"name": name, "default": default, "choices": values, "fixed": len(values) == 1})
            elif type(default) in (int, float):
                lo, hi = ranges.get(name) or (default, default)
                params.append({"name": name, "default": default, "lo": lo, "hi": hi,
                               "is_int": type(default) is int, "fixed": lo == hi})
            else:
                raise ApiError(400, f"{name} 的參數類型暫不支援調優")
        return directory, module.Strategy, frozen, {
            "strategy": code, "symbol": self.app.check_symbol(sheet.info_value("品種")),
            "tf": base_tf, "timeframes": timeframes, "params": params,
        }

    def _batches(self):
        if self.root.is_dir():
            for path in self.root.glob("*/batch.json"):
                if BATCH_RE.fullmatch(path.parent.name):
                    try:
                        yield self.app.load_json(path)
                    except (OSError, ValueError):
                        continue

    def summary(self):
        """HUD 用的輕量摘要：執行中與排隊中的調優批次。讀檔失敗時回零，不拋錯。"""
        empty = {"running": 0, "queued": 0, "active": []}
        try:
            rows = [b for b in self._batches() if b.get("status") in ("queued", "running", "paused")]
            rows.sort(key=lambda b: str(b.get("created", "")))
            active = []
            for b in rows:
                cases = b.get("cases") or []
                active.append({
                    "strategy": b.get("strategy"), "name": b.get("strategy"), "status": b.get("status"),
                    "worker": b.get("worker"),
                    "cases_done": sum(c.get("status") in ("done", "failed") for c in cases),
                    "cases_total": len(cases), "message": b.get("message"),
                })
            return clean({"running": sum(a["status"] == "running" for a in active),
                          "queued": sum(a["status"] != "running" for a in active), "active": active})
        except Exception:
            return empty

    def _ensure_thread(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._dispatch, daemon=True, name="optimizer")
            self.thread.start()

    def describe(self, code, workers=()):
        _, _, frozen, info = self._strategy(code)
        start, end = segment_range(self.app.segments, "tune")
        with self.lock:
            self._ensure_thread()
            batches = sorted((b for b in self._batches() if b["strategy"] == code),
                             key=lambda b: b["created"], reverse=True)
        return {**info, "version": frozen["version"], "start": str(start.date()), "end": str(end.date()),
                "max_cases": MAX_CASES, "workers": list(workers),
                "batches": [self._public(b, include_cases=False) for b in batches]}

    def _write(self, batch):
        path = self.root / batch["id"] / "batch.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(batch, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        os.replace(tmp, path)

    def _market_files(self, request):
        start = pd.Timestamp(request["start"]) - pd.Timedelta(days=request["warmup_days"])
        last = pd.Timestamp(request["end"]) - pd.Timedelta(minutes=1)
        directory = m1_dir(self.app.data_dir, request["symbol"])
        files = {}
        for year in range(start.year, last.year + 1):
            try:
                stat = (directory / f"{year}.parquet").stat()
            except FileNotFoundError:
                continue
            files[str(year)] = [stat.st_size, stat.st_mtime_ns]
        return files

    @staticmethod
    def _public(batch, *, include_cases=True):
        out = {k: v for k, v in batch.items() if k not in {"cases", "market_files"}}
        out["total"] = len(batch["cases"])
        out["completed"] = sum(c["status"] in ("done", "failed") for c in batch["cases"])
        out["failed"] = sum(c["status"] == "failed" for c in batch["cases"])
        out["can_retry_memory"] = bool(batch["worker"] and batch["status"] in ("failed", "done", "paused")
                                       and any(Optimizer._memory_failure(c) for c in batch["cases"]))
        if include_cases:
            out["cases"] = [
                {**{k: v for k, v in c.items() if k != "request"},
                 "message": "Windows 工作站記憶體不足"
                 if Optimizer._memory_failure(c) and not c.get("error_kind") else c["message"]}
                for c in batch["cases"]
            ]
        return clean(out)

    @staticmethod
    def _memory_failure(case):
        return case["status"] == "failed" and (
            case.get("error_kind") == "out_of_memory" or "MemoryError:" in case.get("message", "")
        )

    def retry_memory(self, code, batch_id):
        with self.lock:
            self.get(code, batch_id)
            path = self.root / batch_id / "batch.json"
            batch = json.loads(path.read_text(encoding="utf-8"))
            if not self._public(batch, include_cases=False)["can_retry_memory"]:
                raise ApiError(409, "目前沒有可重試的記憶體不足任務")
            if batch["status"] != "paused" and sum(
                b["status"] in ("queued", "running", "paused") for b in self._batches()
            ) >= 16:
                raise ApiError(409, "調優隊列已滿")
            for case in batch["cases"]:
                if self._memory_failure(case):
                    case.update(status="queued", message="")
                    case.pop("error_kind", None)
            batch.update(status="queued", message="")
            self._write(batch)
            self.wake.set()
            return self._public(batch)

    def get(self, code, batch_id):
        if not BATCH_RE.fullmatch(batch_id):
            raise ApiError(404, "找不到調優批次")
        with self.lock:
            try:
                batch = self.app.load_json(self.root / batch_id / "batch.json")
            except FileNotFoundError:
                raise ApiError(404, "找不到調優批次") from None
            if batch["strategy"] != code:
                raise ApiError(404, "找不到調優批次")
            self._ensure_thread()
            return self._public(batch)

    def submit(self, code, body):
        if not isinstance(body, dict):
            raise ApiError(400, "請求格式不對")
        worker = body.get("worker")
        hosts = load_hosts(settings())
        if worker is not None and (not isinstance(worker, str) or worker not in hosts or not hosts[worker].enabled):
            raise ApiError(400, "請選擇已登記的工作站")
        if worker is not None and not getattr(hosts[worker], "research_enabled", True):
            raise ApiError(400, "此工作站僅供影子行情運行，不接收研究回測或調優")
        directory, factory, frozen, info = self._strategy(code)
        start, end = segment_range(self.app.segments, "tune")
        for key in ("start", "end"):
            if not isinstance(body.get(key), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", body[key]):
                raise ApiError(400, "請輸入有效的調參起訖日期")
        try:
            a, b = (pd.Timestamp(body[k], tz="UTC") for k in ("start", "end"))
        except ValueError:
            raise ApiError(400, "請輸入有效的調參起訖日期") from None
        if not start <= a < b <= end:
            raise ApiError(400, "參數調優只使用調參段")
        basis = body.get("basis", "usd")
        if basis not in BASES:
            raise ApiError(400, "basis 只能是 usd 或 screen")
        client_ref = body.get("client_ref")
        if client_ref is not None and (not isinstance(client_ref, str) or not CLIENT_REF_RE.fullmatch(client_ref)):
            raise ApiError(400, "client_ref 格式不對")
        lots = None
        if basis == "screen":
            if body.get("mode", "manual") != "manual":
                raise ApiError(400, "篩選口徑只接受事前登記的手動網格")
            if body.get("timeframes", [info["tf"]]) != [info["tf"]]:
                raise ApiError(400, "篩選口徑只在策略宣告的判定週期上調參")
            categorical = {p["name"] for p in info["params"] if "choices" in p}
            values = body.get("values")
            if isinstance(values, dict) and categorical & set(values):
                raise ApiError(400, "類別型參數（開關、出場方式切換等）不調")
            lots = self._screen_lots()
        cases = make_cases(info["params"], info["timeframes"], info["tf"], body, MAX_CASES)
        if len(cases) < 2:
            raise ApiError(400, "至少選一個與基準不同的可調組合")
        bt = settings()["backtest"]
        batch_id = uuid.uuid4().hex[:12]
        for idx, case in enumerate(cases, 1):
            case.update(id=f"{idx:02}", status="queued", run_id=None, summary=None, message="")
            form = {"strategy": code, "symbol": info["symbol"], "tf": case["tf"],
                    "start": body["start"], "end": body["end"], "params": case["params"],
                    "cost": bt["cost_model"], "spread": bt.get("spread_pips"), "slippage": bt.get("slippage_pips"),
                    "balance": bt["initial_balance"], "sizing": bt["sizing"],
                    "risk": bt.get("risk_pct"), "lots": bt.get("lots")}
            if basis == "screen":
                form.update(cost="data", spread=None, slippage=0.0, sizing="fixed", risk=None, lots=lots)
            for cost_key in ("commission_usd_per_lot", "trade_through_pips"):
                form[cost_key] = 0.0 if basis == "screen" else bt.get(cost_key, 0.0)
            try:
                case["request"] = validate(self.app, form, strategy_factory=factory, allowed_timeframes=OPTIMIZE_TFS)
                case["request"]["warmup_days"] = bt["warmup_days"]
            except ApiError as exc:
                if case["baseline"]:
                    raise
                case.update(status="failed", message=exc.message)
        if not any(case["status"] == "queued" and not case["baseline"] for case in cases):
            raise ApiError(400, "候選組合均未通過策略參數檢查")
        batch = {"id": batch_id, "strategy": code, "version": frozen["version"], "worker": worker,
                 "mode": body.get("mode", "manual"), "status": "queued",
                 "created": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                 "start": body["start"], "end": body["end"], "cases": cases, "message": "",
                 "basis": basis, "lots": lots, "client_ref": client_ref,
                 "market_files": self._market_files(cases[0]["request"])}
        with self.lock:
            if sum(b["status"] in ("queued", "running", "paused") for b in self._batches()) >= 16:
                raise ApiError(409, "調優隊列已滿")
            target = self.root / batch_id / "strategies" / code
            target.mkdir(parents=True)
            try:
                for name in STRATEGY_FILES:
                    (target / name).write_bytes((directory / name).read_bytes())
                snapshot = freeze_status(target)
                if snapshot != frozen:
                    raise ApiError(409, "策略版本已變更，請重新載入後再送出")
                self._write(batch)
            except (ApiError, OSError, ValueError):
                shutil.rmtree(self.root / batch_id)
                raise
            self._ensure_thread()
            self.wake.set()
            return self._public(batch)

    def _dispatch(self):
        while not self.stop.is_set():
            with self.lock:
                batches = sorted(self._batches(), key=lambda b: b["created"])
                for batch in batches:
                    worker = batch["worker"]
                    if batch["status"] not in ("queued", "running") or worker in self.active:
                        continue
                    if not self.worker_slots.acquire(worker or "local", "optimize"):
                        # Held by another burst job, or the shadow pipelines there leave no room.
                        if (batch["status"] == "queued" and "id" in batch
                                and (worker or "local") not in self.worker_slots.owners()
                                and batch.get("message") != WAITING_FOR_CAPACITY):
                            batch["message"] = WAITING_FOR_CAPACITY
                            try:
                                self._write(batch)
                            except OSError:
                                pass
                        continue
                    self.active.add(worker)
                    thread = threading.Thread(target=self._run_batch, args=(batch,), daemon=True)
                    self.batch_threads.add(thread)
                    try:
                        thread.start()
                    except RuntimeError:
                        self.active.discard(worker)
                        self.batch_threads.discard(thread)
                        self.worker_slots.release(worker or "local", "optimize")
                        raise
            self.wake.wait(5)
            self.wake.clear()

    def _run_batch(self, batch):
        # Batch-local copy avoids mutating objects cached by the console.
        batch = json.loads(json.dumps(batch))
        worker = batch["worker"]
        try:
            host = load_hosts(settings()).get(worker) if worker else None
            if host is not None and not getattr(host, "research_enabled", True):
                batch.update(status="paused", message="此工作站僅供影子行情運行；請選擇家裡工作站或本機")
                with self.lock:
                    self._write(batch)
                return
            if worker:
                readiness = probe(host, mux=True) if host is not None else {}
                waiting = None
                if readiness.get("status") != "worker_ready":
                    waiting = WAITING_FOR_WORKER
                elif (readiness.get("client") or {}).get("accepting") is False:
                    waiting = WAITING_FOR_ACCEPTANCE
                if waiting:
                    if batch["message"] != waiting or batch["status"] != "queued":
                        self._wait_for_worker(batch, waiting)
                    return
            batch.update(status="running", message="")
            for case in batch["cases"]:
                if self.stop.is_set() or case["status"] in ("done", "failed"):
                    continue
                with self.lock:
                    case["status"] = "running"
                    self._write(batch)
                try:
                    root = self.root / batch["id"] / "strategies"
                    snapshot = freeze_status(root / batch["strategy"])
                    if snapshot["status"] != "frozen" or snapshot.get("deps_changed"):
                        raise RuntimeError("凍結快照或引擎版本已變更，請重新校驗策略後再送出")
                    request = case["request"]
                    # Older persisted optimize batches predate these fields;
                    # their historical effective cost was zero.
                    if batch.get("basis") == "screen":
                        request["commission_usd_per_lot"] = 0.0
                        request["trade_through_pips"] = 0.0
                        with self.lock:
                            self._write(batch)
                    else:
                        request.setdefault("commission_usd_per_lot", 0.0)
                        request.setdefault("trade_through_pips", 0.0)
                    start, end = segment_range(self.app.segments, "tune")
                    if not start <= pd.Timestamp(request["start"], tz="UTC") < pd.Timestamp(request["end"], tz="UTC") <= end:
                        raise RuntimeError("調參段設定已變更，請在目前調參段內重新送出")
                    market_files = batch.get("market_files")
                    if market_files is not None and self._market_files(request) != market_files:
                        raise RuntimeError("調參行情已更新，請用同一份行情重新送出整批調優")
                    tag = f"opt-{batch['id']}-{case['id']}"
                    run_id = self.jobs._find_run("", tag)
                    if run_id and not (self.app.run_dir(run_id) / "summary.json").is_file():
                        run_id = None
                    if run_id:
                        params = json.loads((self.app.run_dir(run_id) / "params.json").read_text(encoding="utf-8"))
                        mismatch = backtest_overrides_mismatch(params, request)
                        if mismatch:
                            case["message"] = f"同標籤既有結果成本不符（{mismatch}），重新執行"
                            run_id = None
                    if run_id is None and host:
                        from .optimize_remote import run_remote
                        run_id = run_remote(host, case["request"], root, self.app, tag, cancel_event=self.stop)
                    elif run_id is None:
                        jid = None
                        while True:
                            try:
                                jid = self.jobs.submit_validated(case["request"], strategy_root=root, tag=tag,
                                                                 entrypoint="optimize")["id"]
                                break
                            except ApiError as exc:
                                if exc.status != 429 or self.stop.wait(0.25):
                                    raise
                        while not self.stop.wait(0.5):
                            job = self.jobs.get(jid)
                            if job["status"] == "failed":
                                raise RuntimeError(job["message"])
                            if job["status"] == "done":
                                break
                        else:
                            return
                        run_id = job["run_id"]
                    if self.stop.is_set():
                        case.update(status="queued", message="平台已停止，任務中斷；重啟後會繼續")
                        batch.update(status="queued", message="平台已停止，未完成項目已排回隊列")
                        with self.lock:
                            self._write(batch)
                        return
                    params = json.loads((self.app.run_dir(run_id) / "params.json").read_text(encoding="utf-8"))
                    mismatch = backtest_overrides_mismatch(params, request)
                    if mismatch:
                        raise RuntimeError(f"結果成本與請求不符（{mismatch}），未接受此案例")
                    summary = self.app.load_json(self.app.run_dir(run_id) / "summary.json")
                    if not isinstance(summary, dict):
                        raise RuntimeError("結果 summary 格式不正確，未接受此案例")
                    if market_files is not None and self._market_files(request) != market_files:
                        raise RuntimeError("調參行情已更新，請用同一份行情重新送出整批調優")
                    metrics = {k: summary.get(k) for k in METRICS}
                    if metrics["n_trades"] == 0:
                        metrics.update(net_pnl_usd=0, max_drawdown_pct=0)
                    pips = None
                    if batch.get("basis") == "screen":
                        pips = clean(self._pip_metrics(run_id, request["symbol"], batch["lots"], summary))
                    case.update(status="done", run_id=run_id, summary=clean(metrics))
                    if pips is not None:
                        case["pips"] = pips
                    if batch.get("basis") == "screen":
                        case["costs"] = {"commission_usd_per_lot": request.get("commission_usd_per_lot", 0.0),
                                         "trade_through_pips": request.get("trade_through_pips", 0.0)}
                except WorkerMemoryError as exc:
                    with self.lock:
                        case.update(status="failed", error_kind="out_of_memory", message=str(exc))
                        batch.update(status="paused", message=str(exc))
                        self._write(batch)
                    return
                except (OSError, ValueError, RuntimeError, ApiError, subprocess.SubprocessError) as exc:
                    if self.stop.is_set():
                        case.update(status="queued", message="平台已停止，任務中斷；重啟後會繼續")
                        batch.update(status="queued", message="平台已停止，未完成項目已排回隊列")
                        with self.lock:
                            self._write(batch)
                        return
                    if host and probe(host, mux=True)["status"] != "worker_ready":
                        self._wait_for_worker(batch)
                        return
                    case.update(status="failed", message=str(exc)[-500:])
                with self.lock:
                    self._write(batch)
            if not self.stop.is_set():
                batch["status"] = "done" if any(c["status"] == "done" for c in batch["cases"]) else "failed"
                with self.lock:
                    self._write(batch)
        finally:
            with self.lock:
                if worker in self.active:
                    self.active.remove(worker)
                    self.worker_slots.release(worker or "local", "optimize")
                self.batch_threads.discard(threading.current_thread())

    @staticmethod
    def _screen_lots() -> float:
        lots = (settings().get("screen") or {}).get("lots")
        if isinstance(lots, bool) or not isinstance(lots, (int, float)) or not 0 < float(lots) <= 100:
            raise ApiError(500, "settings.yaml 的 screen.lots 無效")
        return float(lots)

    def _pip_metrics(self, run_id, symbol, lots, summary):
        """篩選口徑的點數成績：直接調用篩選用的 fx.screen.core.metrics（同一函數、同一手數）。"""
        from ..screen.core import metrics as screen_metrics

        trades = self.app.load_json(self.app.run_dir(run_id) / "trades.json")
        result = {"trades": [{"pnl_usd": float(t["pnl_usd"]), "pnl_pips": float(t["pnl_pips"]),
                              "size_factor": float(t.get("size_factor", 1.0)),
                              "n_partials": len(t.get("partial_exits") or ())} for t in trades],
                  "n_rejects": summary.get("n_rejects", 0)}
        return screen_metrics(result, self.app.symbols[symbol], float(lots))

    def _wait_for_worker(self, batch, message=WAITING_FOR_WORKER):
        with self.lock:
            batch.update(status="queued", message=message)
            for case in batch["cases"]:
                if case["status"] == "running":
                    case["status"] = "queued"
            self._write(batch)
