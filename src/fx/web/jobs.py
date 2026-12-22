"""改參數重跑：校驗表單 → 組裝命令行 → 子進程跑 `python -m fx backtest`，最多同時 2 個，其餘排隊。

不傳 --holdout；終點晚於保留段起點的請求在到達子進程之前就被拒絕。
"""
from __future__ import annotations

import math
import json
import os
import queue
import re
import hashlib
import subprocess
import sys
import threading
import time
import uuid
import signal
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pandas as pd

from .api import RERUN_TFS, ApiError, App
from ..backtest.costs import backtest_overrides_mismatch, validate_cost_value
from ..edge.outbox import atomic_write_json
from ..genflow import worker_process
from ..operations.admission import AdmissionClosed

OPTIMIZE_TFS = list(RERUN_TFS)
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
PARAM_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}")
ROOT = Path(__file__).resolve().parents[3]


def _num(form: dict, name: str, label: str, lo: float, hi: float, *, lo_open=False, required=True,
         numeric_only=False):
    v = form.get(name)
    if v is None or (v == "" and not numeric_only):
        if required:
            raise ApiError(400, f"請填寫{label}")
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) and (numeric_only or not isinstance(v, str)):
        raise ApiError(400, f"{label}應為數字")
    try:
        x = float(v)
    except (OverflowError, TypeError, ValueError):
        raise ApiError(400, f"{label}應為數字") from None
    if not math.isfinite(x) or x > hi or x < lo or (lo_open and x <= lo):
        rng = f"大於 {lo:g}" if lo_open else f"不小於 {lo:g}"
        raise ApiError(400, f"{label}須{rng}且不大於 {hi:g}")
    return x


def _fmt(x) -> str:
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, int):
        return str(x)
    x = float(x)
    return str(int(x)) if x.is_integer() and abs(x) < 1e15 else repr(x)


def reject_protected_segments(app: App, start: pd.Timestamp, end: pd.Timestamp) -> None:
    """驗證段只留給篩選流程，保留段誰都不跑：控制台各處的回測區間與兩段有任何重疊一律拒絕。"""
    from ..backtest.segments import segment_range
    for name, label in (("validate", "驗證段"), ("holdout", "保留段")):
        if name not in app.segments:
            continue
        a, b = segment_range(app.segments, name)
        if (b is None or start < b) and (a is None or end > a):
            span = f"{a.date()} 起" if b is None else f"{a.date()} 至 {b.date()}"
            who = "只留給篩選使用" if name == "validate" else "不在平台上跑"
            raise ApiError(400, f"{label}（{span}）{who}，這裡不能跑；請把區間放在 {a.date()} 之前")


def validate(app: App, form: dict, *, strategy_factory=None, allowed_timeframes=None) -> dict:
    """校驗表單並返回規整後的請求；任何不合規都拋 ApiError(400)。"""
    if not isinstance(form, dict):
        raise ApiError(400, "請求格式不對")
    key = form.get("strategy")
    if not isinstance(key, str) or (strategy_factory is None and key not in app.registry):
        raise ApiError(400, "未知策略")
    factory = strategy_factory or app.registry[key]
    symbol = app.check_symbol(form.get("symbol"))
    if strategy_factory is None:
        from ..stratgen.trial_symbol import cross_symbol_block
        blocked = cross_symbol_block(app.strategies_dir / key, symbol)
        if blocked:
            raise ApiError(400, blocked)
    tf = form.get("tf")
    if allowed_timeframes is None:
        allowed_timeframes = app.rerun_timeframes(key)
    if tf not in allowed_timeframes:
        raise ApiError(400, f"判定週期只能是 {'、'.join(allowed_timeframes)}")
    dates = {}
    for name, label in (("start", "起始日期"), ("end", "結束日期")):
        v = form.get(name)
        if not isinstance(v, str) or not DATE_RE.fullmatch(v):
            raise ApiError(400, f"{label}格式應為 年-月-日")
        try:
            dates[name] = pd.Timestamp(v, tz="UTC")
        except ValueError:
            raise ApiError(400, f"{label}不是有效日期") from None
    if not dates["start"] < dates["end"]:
        raise ApiError(400, "起始日期須早於結束日期")
    cut = app.holdout_start
    if dates["end"] > cut or dates["start"] >= cut:
        raise ApiError(400, f"平台不跑保留段：結束日期最晚只能是 {cut.date()}（不含當天）")
    reject_protected_segments(app, dates["start"], dates["end"])
    if dates["start"] < pd.Timestamp("2000-01-01", tz="UTC"):
        raise ApiError(400, "起始日期太早")

    cost = form.get("cost")
    if cost not in ("data", "fixed"):
        raise ApiError(400, "成本模式只能是「用數據自帶點差」或「統一指定點差」")
    base = form.get("base_run")
    source_params = {}
    if base is not None:
        source_dir = app.run_dir(base)
        try:
            source_params = app.load_json(source_dir / "params.json")
        except (OSError, ValueError):
            raise ApiError(400, f"無法讀取來源回測 {base} 的參數") from None
        if not isinstance(source_params, dict):
            raise ApiError(400, f"來源回測 {base} 的參數格式不對")
    spread = _num(form, "spread", "點差（spread）", 0, 100, lo_open=True, required=cost == "fixed", numeric_only=True)
    slippage = _num(form, "slippage", "滑點（slippage）", 0, 100, required=False, numeric_only=True) or 0.0
    costs = {}
    for field, label in (("commission_usd_per_lot", "每手佣金（美元）"),
                         ("trade_through_pips", "穿價點數")):
        if field in form or base is not None:
            value = form[field] if field in form else source_params.get(field, 0.0)
            try:
                costs[field] = validate_cost_value(value, field)
            except (OverflowError, TypeError, ValueError):
                raise ApiError(400, f"{label}（{field}）應為有限非負數字") from None
    sizing = form.get("sizing")
    if sizing == "risk":
        size = _num(form, "risk", "每筆風險百分比", 0, 100, lo_open=True)
    elif sizing == "fixed":
        size = _num(form, "lots", "固定手數", 0, 100, lo_open=True)
    else:
        raise ApiError(400, "倉位方式只能是「按風險比例」或「固定手數」")
    balance = _num(form, "balance", "初始資金", 0, 1e9, lo_open=True)

    params = form.get("params") or {}
    if not isinstance(params, dict):
        raise ApiError(400, "策略參數格式不對")
    defaults = dict(getattr(factory(), "params", {}) or {})
    clean_params = {}
    for k, v in params.items():
        if not isinstance(k, str) or not PARAM_NAME_RE.fullmatch(k):
            raise ApiError(400, "策略參數名不對")
        if k not in defaults:
            raise ApiError(400, f"這個策略沒有參數 {k}")
        if isinstance(defaults[k], bool):
            if not isinstance(v, bool):
                raise ApiError(400, f"策略參數 {k} 應為 true 或 false")
            clean_params[k] = v
            continue
        if isinstance(v, str):
            try:
                v = float(v) if v.strip() else None
            except ValueError:
                raise ApiError(400, f"策略參數 {k} 應為數字") from None
        if (v is None or isinstance(v, bool) or not isinstance(v, (int, float))
                or not math.isfinite(float(v))):
            raise ApiError(400, f"策略參數 {k} 應為數字")
        if isinstance(defaults[k], int) and not isinstance(defaults[k], bool):
            if not float(v).is_integer():
                raise ApiError(400, f"策略參數 {k} 應為整數")
            v = int(v)
        elif isinstance(defaults[k], float):
            v = float(v)
        clean_params[k] = v
    try:
        factory(**clean_params)
    except (ValueError, TypeError) as e:
        raise ApiError(400, f"策略參數不被接受：{e}") from None

    return {"strategy": key, "symbol": symbol, "tf": tf, "start": form["start"], "end": form["end"],
            "cost": cost, "spread": spread, "slippage": slippage, "sizing": sizing, "size": size,
            "balance": balance, "params": clean_params, "base_run": base, **costs}


def build_argv(req: dict, tag: str, python: str = sys.executable) -> list[str]:
    """把規整後的請求組裝成命令行。永遠不含 --holdout。"""
    argv = [python, "-m", "fx", "backtest", "--strategy", req["strategy"], "--symbol", req["symbol"],
            "--tf", req["tf"], "--start", req["start"], "--end", req["end"], "--cost", req["cost"]]
    if req.get("spread") is not None:
        argv += ["--spread", _fmt(req["spread"])]
    argv += ["--slippage", _fmt(req["slippage"])]
    for field, flag in (("commission_usd_per_lot", "--commission"),
                        ("trade_through_pips", "--trade-through")):
        value = validate_cost_value(req.get(field, 0.0), field)
        if value:
            argv += [flag, _fmt(value)]
    argv += ["--risk" if req["sizing"] == "risk" else "--lots", _fmt(req["size"])]
    argv += ["--balance", _fmt(req["balance"])]
    if req.get("warmup_days") is not None:
        argv += ["--warmup-days", str(req["warmup_days"])]
    for k in sorted(req["params"]):
        argv += ["--param", f"{k}={_fmt(req['params'][k])}"]
    argv += ["--tag", tag]
    assert "--holdout" not in argv
    return argv


def build_rerun_preview(app: App, base_run: str, form: dict) -> dict:
    """Normalize a rerun and describe its effective conditions against its source run.

    The returned fingerprint binds confirmation to both normalized input and the
    evidence available in the source params.json. Absent legacy evidence is kept
    explicitly unknown instead of being guessed.
    """
    source_dir = app.run_dir(base_run)
    try:
        source = app.load_json(source_dir / "params.json")
    except (OSError, ValueError):
        raise ApiError(400, f"無法讀取來源回測 {base_run} 的參數") from None
    if not isinstance(source, dict):
        raise ApiError(400, f"來源回測 {base_run} 的參數格式不對")
    # Keep the recorded identity separate from the key used to execute today.
    # Registry/run-id inference is useful for selecting an executable strategy,
    # but it is not evidence of what the historical run recorded.
    key = app.strategy_key(source, base_run)
    historical_strategy = source.get("strategy_key")
    if not historical_strategy:
        historical_strategy = source.get("strategy")
    if not historical_strategy:
        historical_strategy = None
    source_freeze = source.get("strategy_freeze")
    # Seed safe, reusable values from the recorded run; caller values take precedence.
    seeded = {
        "base_run": base_run, "strategy": key, "symbol": source.get("symbol"),
        "tf": source.get("timeframe"), "start": str(source.get("start", ""))[:10],
        "end": str(source.get("end", ""))[:10], "cost": source.get("cost_model"),
        "spread": source.get("spread_pips"), "slippage": source.get("slippage_pips"),
        "sizing": source.get("sizing"), "risk": source.get("risk_pct"),
        "lots": source.get("lots"), "balance": source.get("initial_balance"),
        "commission_usd_per_lot": source.get("commission_usd_per_lot", 0.0),
        "trade_through_pips": source.get("trade_through_pips", 0.0),
        "params": source.get("strategy_params") or {},
    }
    seeded.update(form if isinstance(form, dict) else {})
    if seeded.get("strategy") != key and not (isinstance(form, dict) and form.get("params")):
        seeded["params"] = {}
    recorded_days = source.get("warmup_days")
    warmup_days = recorded_days if type(recorded_days) is int and recorded_days >= 0 else None
    warmup_inherited = warmup_days is not None
    try:
        # CLI records actual warmup_from even on versions predating warmup_days.
        days = (pd.Timestamp(source["start"]) - pd.Timestamp(source["warmup_from"])).total_seconds() / 86400
        if warmup_days is None and days >= 0 and float(days).is_integer():
            warmup_days = int(days)
            warmup_inherited = True
    except (KeyError, TypeError, ValueError):
        pass
    warmup_summary = "沿用來源實際預熱 {} 天".format(warmup_days) if warmup_inherited else \
        "來源未記錄預熱起點；依目前 CLI 預設值"
    if warmup_days is None:
        # CLI's configured fallback is captured now so queued work cannot inherit
        # a later default silently. settings() reads settings.yaml, not local secrets.
        from ..data.config import settings
        warmup_days = int(settings()["backtest"]["warmup_days"])
        warmup_summary = f"來源未記錄預熱起點；固定目前 CLI 預設 {warmup_days} 天"
    req = validate(app, seeded)
    effective_params = dict(getattr(app.registry[req["strategy"]](**req["params"]), "params", {}) or {})
    req["_effective_strategy_params"] = effective_params
    original_warmup = warmup_days if warmup_inherited else None
    from ..stratgen.warmup import resolve
    plan = resolve(app.strategies_dir / req["strategy"], req["start"], warmup_days,
                   data_dir=app.data_dir, symbol=req["symbol"], variants=[effective_params])
    if plan.days > warmup_days:
        warmup_summary = f"依規則單的回看需求，預熱由 {warmup_days} 天延長至 {plan.days} 天"
        warmup_days = plan.days
        warmup_inherited = False
    if plan.warning:
        req["_warmup_warning"] = plan.warning
        warmup_summary += "。起跑前歷史不足，部分指標會延後就緒。"
    req["warmup_days"] = warmup_days
    from ..cli import _freeze_status
    from ..strategies import BUILTIN
    try:
        current_freeze = _freeze_status(req["strategy"], BUILTIN)
    except (OSError, ValueError, TypeError, RuntimeError):
        current_freeze = None
    new_conditions = {
        "strategy": req["strategy"], "symbol": req["symbol"], "timeframe": req["tf"],
        "start": req["start"], "end": req["end"], "cost_model": req["cost"],
        # Preserve the supplied CLI argument in the preview even in data mode;
        # the CLI records --spread while execution costs remain data-derived.
        "spread_pips": req["spread"],
        "spread_floor_enabled": False, "spread_floor_pips": None,
        "slippage_pips": req["slippage"], "commission_usd_per_lot": req.get("commission_usd_per_lot", 0.0),
        "trade_through_pips": req.get("trade_through_pips", 0.0), "sizing": req["sizing"],
        "size": req["size"], "initial_balance": req["balance"], "strategy_params": effective_params,
        "strategy_freeze": current_freeze,
        "warmup_days": warmup_days,
    }
    source_map = {
        "strategy": historical_strategy, "symbol": source.get("symbol"), "timeframe": source.get("timeframe"),
        "start": source.get("start"), "end": source.get("end"),
        "cost_model": source.get("cost_model"), "spread_pips": source.get("spread_pips"),
        "spread_floor_enabled": source.get("spread_floor_enabled"), "spread_floor_pips": source.get("spread_floor_pips"),
        "slippage_pips": source.get("slippage_pips"), "commission_usd_per_lot": source.get("commission_usd_per_lot"),
        "trade_through_pips": source.get("trade_through_pips"), "sizing": source.get("sizing"),
        "size": source.get("risk_pct") if source.get("sizing") == "risk" else source.get("lots"),
        "initial_balance": source.get("initial_balance"), "strategy_params": source.get("strategy_params"),
        "strategy_freeze": source_freeze,
    }
    labels = {"strategy": "策略／registry 身份", "symbol": "品種", "timeframe": "週期", "start": "起始日期", "end": "結束日期",
              "cost_model": "成本模式", "spread_pips": "固定點差", "spread_floor_enabled": "點差下限",
              "spread_floor_pips": "點差下限數值", "slippage_pips": "滑點", "commission_usd_per_lot": "每手佣金",
              "trade_through_pips": "穿價點數", "sizing": "倉位方式", "size": "倉位大小",
              "initial_balance": "初始資金", "strategy_params": "策略參數", "strategy_freeze": "策略實作版本"}
    rows = []
    for field, label in labels.items():
        old = source_map.get(field)
        new = new_conditions.get(field)
        policy = "平台政策：重跑時停用點差下限" if field == "spread_floor_enabled" else ""
        if field == "spread_pips" and req["cost"] == "data" and req.get("spread") is not None:
            label = "點差參數（點）"
            policy = "新點差值依 CLI 記錄，data 成本模式仍採用數據自帶點差"
        if field == "strategy_freeze":
            policy = "重跑使用目前 registry 實作；歷史與目前 freeze 分別列出"
        presence = {"spread_pips": "spread_pips", "spread_floor_enabled": "spread_floor_enabled",
                    "spread_floor_pips": "spread_floor_pips", "slippage_pips": "slippage_pips",
                    "commission_usd_per_lot": "commission_usd_per_lot", "trade_through_pips": "trade_through_pips",
                    "initial_balance": "initial_balance", "strategy_params": "strategy_params"}
        known = field in source_map and (old is not None or
                (field in presence and presence[field] in source))
        if field == "strategy":
            known = historical_strategy is not None
        if field == "strategy_freeze":
            known = isinstance(source_freeze, dict) and any(
                source_freeze.get(name) not in (None, "")
                for name in ("status", "version", "code_sha256", "sheet_sha256")
            )
        same = old == new
        if field in ("start", "end") and old is not None:
            try:
                old_ts = pd.Timestamp(old)
                new_ts = pd.Timestamp(new)
                old_ts = old_ts.tz_localize("UTC") if old_ts.tzinfo is None else old_ts.tz_convert("UTC")
                new_ts = new_ts.tz_localize("UTC") if new_ts.tzinfo is None else new_ts.tz_convert("UTC")
                same = old_ts == new_ts
            except (TypeError, ValueError):
                pass
        rows.append({"field": field, "label": label, "original": old if known else None,
                     "new": new, "proposed": new,
                     "status": "unknown" if not known else "same" if same else "changed",
                     "known": known, "policy": policy})
    old_warmup = original_warmup
    warmup_known = old_warmup is not None
    rows.append({"field": "warmup", "label": "預熱天數", "original": old_warmup,
                 "new": warmup_days, "proposed": warmup_days, "inherited": warmup_inherited,
                 "status": "unknown" if not warmup_known else "same" if old_warmup == warmup_days else "changed",
                 "known": warmup_known, "policy": "以來源天數或目前預設為下限，按規則單延長"})
    binding = {"base_run": base_run, "request": req, "source": source_map, "rows": rows}
    fingerprint = hashlib.sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode()).hexdigest()
    return {"request": req, "source": source_map, "rows": rows, "fingerprint": fingerprint,
            "summary": warmup_summary, "strategy_freeze": source_freeze,
            "current_strategy_freeze": current_freeze}


def rerun_audit_from_preview(base_run: str, preview: dict) -> dict:
    """Build the single execution/audit envelope from a confirmed preview."""
    req = preview["request"]
    return {"base_run": base_run, "fingerprint": preview["fingerprint"],
            "source": preview["source"], "rows": preview["rows"],
            "strategy_freeze": preview["current_strategy_freeze"],
            "effective_strategy_params": req.get("_effective_strategy_params", {}),
            "warmup_summary": preview["summary"],
            **({"warmup_warning": req["_warmup_warning"]} if req.get("_warmup_warning") else {})}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalized_caller_form(form: dict, req: dict) -> dict:
    """Project caller-owned fields onto their validated normalized values."""
    fields = ("strategy", "symbol", "tf", "start", "end", "cost", "spread", "slippage",
              "sizing", "balance", "base_run", "commission_usd_per_lot", "trade_through_pips")
    normalized = {name: req[name] for name in fields if name in form and name in req}
    size_field = {"risk": "risk", "fixed": "lots"}.get(req.get("sizing"))
    if size_field in form and "size" in req:
        normalized[size_field] = req["size"]
    if "params" in form:
        normalized["params"] = req["params"]
    return normalized


def popen_runner(argv, env, cwd, on_start=None, *, owner_fd=None):
    launch = subprocess.Popen
    if owner_fd is not None:
        worker_process.bind_owner(owner_fd)
        launch = worker_process.launch
    proc = launch(argv, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")
    if on_start:
        on_start(proc)
    out, err = proc.communicate()
    return proc.returncode, out, err


class JobManager:
    def __init__(self, app: App, *, workers: int = 2, runner=popen_runner, env: dict | None = None,
                 python: str = sys.executable, cwd: Path = ROOT, queue_capacity: int | None = None,
                 completed_idempotency_ttl: float = 900, admission=None, worker_slots=None):
        self.app = app
        self.runner = runner
        self.owner_fd = getattr(app, "research_owner_fd", None)
        self.state_path = app.runs_dir / "_backtest" / "jobs.json" if self.owner_fd is not None else None
        self.admission = admission
        self.worker_slots = worker_slots
        self.python = python
        self.cwd = Path(cwd)
        self.env = {**os.environ, **(env or {}), "FX_RUNS_DIR": str(app.runs_dir),
                    "FX_DATA_DIR": str(app.data_dir), "PYTHONIOENCODING": "utf-8", "FX_WEB_BACKTEST": "1"}
        self.jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        if queue_capacity is None:
            from ..data.config import settings
            queue_capacity = settings().get("backtest", {}).get("max_queued_jobs", 8)
        if isinstance(queue_capacity, bool) or not isinstance(queue_capacity, int) or queue_capacity <= 0:
            raise ValueError("queue_capacity must be a positive integer")
        self.queue_capacity = queue_capacity
        self.completed_idempotency_ttl = max(0.0, float(completed_idempotency_ttl))
        self._idempotency: dict[str, tuple[str, str, float | None]] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._stopping = False
        self._shutdown_lock = threading.Lock()
        if self.state_path is not None and self.state_path.exists():
            self._restore()
        self._threads = [threading.Thread(target=self._worker, daemon=True, name=f"rerun-{i}")
                         for i in range(workers)]
        for t in self._threads:
            t.start()

    def _save(self):
        if self.state_path is None:
            return
        # Optimizer cases have their own durable batch, tag and replay contract.
        jobs = [{k: v for k, v in self.jobs[jid].items() if k != "argv"}
                for jid in self._order if self.jobs[jid]["entrypoint"] == "web"]
        web_ids = {job["id"] for job in jobs}
        keys = {key: value for key, value in self._idempotency.items() if value[1] in web_ids}
        atomic_write_json(self.state_path, {"schema": 1, "jobs": jobs, "idempotency": keys})

    def _restore(self):
        data = json.loads(self.state_path.read_bytes())
        if data.get("schema") != 1 or not isinstance(data.get("jobs"), list):
            raise ValueError("手動回測佇列格式不符")
        self._idempotency = data["idempotency"]
        for job in data["jobs"]:
            jid = job["id"]
            if (not re.fullmatch("[a-f0-9]{8}", jid) or jid in self.jobs or job["entrypoint"] != "web"
                    or job["status"] not in ("queued", "running", "done", "failed")):
                raise ValueError("手動回測收據格式不符")
            job["argv"] = build_argv(job["request"], job["tag"], self.python)
            self.jobs[jid] = job
            self._order.append(jid)
            if job["status"] == "running" or job.pop("check_result", False):
                self._restore_running(job, crash=job["status"] == "running")
            if job["status"] == "queued":
                self._q.put(jid)
        self._save()

    def _restore_running(self, job, *, crash):
        # The owner flock is inherited by the supervisor until its entire workload stops.
        run_id = self.completed_run(job["tag"], job["request"], "web")
        if run_id:
            job.update(status="done", run_id=run_id, finished=_now(), message="已核對並接回完成的回測結果")
            self._expire_keys(job)
            return
        if not crash:
            return
        job["interruptions"] = job.get("interruptions", 0) + 1
        if job["interruptions"] >= 3:
            job.update(status="failed", finished=_now(), message="同一回測已連續中斷三次，請核對後再提交")
            self._expire_keys(job)
        else:
            job.update(status="queued", started=None, message="上次回測已停止，等待續跑")

    def completed_run(self, tag, request, entrypoint):
        """After a crash there was no exit code. Check the artifact identity and final file counts."""
        for path in sorted(self.app.runs_dir.glob("*_" + tag), reverse=True):
            try:
                directory = self.app.run_dir(path.name)
                params = self.app.load_json(directory / "params.json")
                summary = self.app.load_json(directory / "summary.json")
                expected = {"tag": tag, "entrypoint": entrypoint, "run_id": path.name,
                            "strategy_key": request["strategy"], "timeframe": request["tf"], "symbol": request["symbol"]}
                if (not isinstance(summary, dict) or any(params.get(k) != v for k, v in expected.items())
                        or any(pd.to_datetime(params.get(k), utc=True) != pd.to_datetime(request[k], utc=True)
                               for k in ("start", "end"))
                        or any(params.get("strategy_params", {}).get(k) != v for k, v in request.get("params", {}).items())
                        or params.get("rerun_audit") != request.get("rerun_audit")
                        or backtest_overrides_mismatch(params, request)):
                    continue
                files = ["trades", "rejects"] + (["orders"] if summary.get("n_orders") else [])
                for name in files:
                    rows = self.app.load_json(directory / (name + ".json"))
                    if not isinstance(rows, list) or summary.get("n_" + name) != len(rows):
                        break
                else:
                    return path.name
            except (OSError, ValueError, TypeError, AttributeError, KeyError, ApiError):
                continue
        return None

    def _expire_keys(self, job):
        ttl = self.completed_idempotency_ttl if job["status"] == "done" else 0
        for key, (digest, jid, _) in list(self._idempotency.items()):
            if jid == job["id"]:
                self._idempotency[key] = (digest, jid, time.time() + ttl)

    def submit(self, form: dict, idempotency_key: str | None = None, *, require_preview: bool = False) -> dict:
        if not isinstance(form, dict):
            raise ApiError(400, "請求格式不對")
        arguments_fingerprint = form.get("preview_fingerprint")
        idempotency_key = idempotency_key or form.get("idempotency_key")
        form = {k: v for k, v in form.items() if k not in {"preview_fingerprint", "idempotency_key"}}
        if require_preview and form.get("base_run") is not None:
            # A confirmed rerun is identified by exactly what the caller confirmed,
            # including the preview fingerprint. This stays stable if source files,
            # strategy defaults, or CLI defaults change between retry and lookup.
            identity = {**form, "preview_fingerprint": arguments_fingerprint}

            def build_confirmed_request():
                if not isinstance(form.get("base_run"), str):
                    raise ApiError(400, "請先選擇來源回測並確認重跑條件")
                preview = build_rerun_preview(self.app, form["base_run"], form)
                if arguments_fingerprint != preview["fingerprint"]:
                    raise ApiError(409, "重跑條件已變更，請重新檢視並確認")
                req = preview["request"]
                req["rerun_audit"] = rerun_audit_from_preview(form["base_run"], preview)
                return req

            return self.submit_validated(
                None, idempotency_key=idempotency_key, _idempotency_payload=identity,
                _request_builder=build_confirmed_request,
            )
        if form.get("base_run") is not None:
            if not isinstance(form.get("base_run"), str):
                raise ApiError(400, "請先選擇來源回測並確認重跑條件")
            preview = build_rerun_preview(self.app, form["base_run"], form)
            req = preview["request"]
            caller_payload = _normalized_caller_form(form, req)
        else:
            req = validate(self.app, form)
            caller_payload = req.copy()
        if req.get("base_run") is None:
            from ..data.config import settings
            bt = settings()["backtest"]
            req.setdefault("commission_usd_per_lot", bt.get("commission_usd_per_lot", 0.0))
            req.setdefault("trade_through_pips", bt.get("trade_through_pips", 0.0))
        return self.submit_validated(req, idempotency_key=idempotency_key,
                                     _idempotency_payload=caller_payload)

    def submit_validated(self, req: dict | None, *, strategy_root: Path | None = None, tag: str | None = None,
                         entrypoint: str = "web", idempotency_key: str | None = None,
                         _idempotency_payload: dict | None = None,
                         _request_builder: Callable[[], dict] | None = None) -> dict:
        # Internal optimize jobs have their own case identity and must never alias
        # a user submitted web backtest.
        dedupe = entrypoint == "web"
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 200:
                raise ApiError(400, "冪等鍵格式不正確")
            dedupe = True
        with self._lock:
            if self._stopping:
                raise ApiError(503, "平台正在停止，暫時不能提交任務")
            hash_content = req if _idempotency_payload is None else _idempotency_payload
            try:
                request_hash = hashlib.sha256(json.dumps(
                    hash_content, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")).hexdigest()
            except (TypeError, ValueError, OverflowError, RecursionError):
                raise ApiError(400, "請求格式不對") from None
            now = time.time()
            if dedupe:
                # Explicit client keys identify a submission across changed form content;
                # without one, identical active/recent web requests collapse by content.
                idem = f"key:{idempotency_key}" if idempotency_key is not None else f"content:{request_hash}"
                previous = self._idempotency.get(idem)
                if previous:
                    old_hash, old_jid, expires = previous
                    old_job = self.jobs.get(old_jid)
                    if expires is not None and expires < now:
                        self._idempotency.pop(idem, None)
                    elif old_hash != request_hash:
                        raise ApiError(409, "冪等鍵已用於不同回測內容")
                    elif old_job is not None:
                        result = self.public(old_job)
                        result["deduplicated"] = True
                        return result
                # Trim expired completed entries while holding the same lock used
                # for admission and job insertion.
                for key, (digest, old_jid, expires) in list(self._idempotency.items()):
                    if expires is not None and expires < now:
                        self._idempotency.pop(key, None)
            if _request_builder is not None:
                req = _request_builder()
            if req is None:
                raise ApiError(400, "請求格式不對")
            # In service mode the optimizer already holds the local slot. Its single
            # case must enter even when manual jobs fill the queue waiting on that slot.
            waiting = (sum(j["status"] == "queued" and j["entrypoint"] == "web" for j in self.jobs.values())
                       if self.state_path is not None else self._q.qsize())
            if waiting >= self.queue_capacity and (self.state_path is None or entrypoint == "web"):
                raise ApiError(429, f"回測佇列已滿（最多等待 {self.queue_capacity} 項），請稍後再試")
            jid = uuid.uuid4().hex[:8]
            while jid in self.jobs:
                jid = uuid.uuid4().hex[:8]
            job_tag = tag or f"web-{jid}"
            job = {"id": jid, "status": "queued", "created": _now(), "started": None, "finished": None,
                   "request": req, "argv": build_argv(req, job_tag, self.python), "tag": job_tag,
                   "entrypoint": entrypoint, "base_run": req["base_run"], "run_id": None, "message": ""}
            if strategy_root is not None:
                job["strategy_root"] = str(strategy_root)
            self.jobs[jid] = job
            self._order.append(jid)
            if dedupe:
                idem = f"key:{idempotency_key}" if idempotency_key is not None else f"content:{request_hash}"
                self._idempotency[idem] = (request_hash, jid, None)
            if entrypoint == "web":
                try:
                    self._save()
                except OSError as exc:
                    self.jobs.pop(jid)
                    self._order.pop()
                    if dedupe:
                        self._idempotency.pop(idem)
                    raise ApiError(503, "無法保存手動回測，請檢查儲存空間") from exc
            self._q.put(jid)
        return self.public(job)

    @staticmethod
    def public(job: dict) -> dict:
        return {k: job[k] for k in ("id", "status", "created", "started", "finished", "request",
                                    "base_run", "run_id", "message")}

    def get(self, jid: str) -> dict:
        if not isinstance(jid, str) or not re.fullmatch(r"[0-9a-f]{8}", jid) or jid not in self.jobs:
            raise ApiError(404, "找不到這個任務")
        with self._lock:
            return self.public(self.jobs[jid])

    def list(self) -> list[dict]:
        with self._lock:
            return [self.public(self.jobs[j]) for j in reversed(self._order)]

    def _worker(self):
        while True:
            jid = self._q.get()
            if jid is None:
                return
            job = self.jobs[jid]
            with self._lock:
                if self._stopping:
                    if self.state_path is None or job["entrypoint"] != "web":
                        job.update(status="failed", finished=_now(), message="平台已關閉，任務未運行")
                    continue
            manual = job["entrypoint"] == "web"
            pool = self.worker_slots if manual else None
            gate = self.admission if manual else None
            reserved = False
            try:
                with gate.work_lease("manual-backtest:" + jid) if gate else nullcontext():
                    if pool is not None and not pool.acquire("local", "backtest", job_id=jid):
                        raise AdmissionClosed("等待本機空出運算位置")
                    reserved = pool is not None
                    with self._lock:
                        if self._stopping:
                            if reserved:
                                pool.release("local", "backtest", job_id=jid)
                            if self.state_path is None or not manual:
                                job.update(status="failed", finished=_now(), message="平台已關閉，任務未運行")
                            continue
                        job.update(status="running", started=_now())
                        if manual:
                            self._save()
            except AdmissionClosed:
                self._q.put(jid)
                time.sleep(0.2)
                continue
            except (OSError, ValueError, RuntimeError) as exc:
                if reserved:
                    pool.release("local", "backtest", job_id=jid)
                with self._lock:
                    job.update(status="queued", started=None, message=f"派工暫停（{type(exc).__name__}）")
                self._q.put(jid)
                time.sleep(0.5)
                continue
            try:
                env = self.env
                if job.get("entrypoint"):
                    env = {**env, "FX_ENTRYPOINT": job["entrypoint"]}
                if "strategy_root" in job:
                    env = {**env, "FX_STRATEGIES_DIR": job["strategy_root"]}
                audit = job["request"].get("rerun_audit")
                if audit:
                    env = {**env, "FX_RERUN_AUDIT": json.dumps(audit, ensure_ascii=False, sort_keys=True)}
                if manual and self.owner_fd is not None:
                    start = pd.Timestamp(job["request"]["start"], tz="UTC")
                    end = pd.Timestamp(job["request"]["end"], tz="UTC")
                    if start >= end or end > self.app.holdout_start:
                        raise ApiError(409, "回測日期已超出目前可用區間")
                    reject_protected_segments(self.app, start, end)
                options = {"owner_fd": self.owner_fd} if self.runner is popen_runner else {}
                rc, out, err = self.runner(job["argv"], env, str(self.cwd),
                                           on_start=lambda p, j=jid: self._register_proc(j, p), **options)
            except Exception as e:                      # 子進程起不來
                rc, out, err = -1, "", f"{type(e).__name__}: {e}"
            finally:
                if reserved:
                    pool.release("local", "backtest", job_id=jid)
                with self._lock:
                    self._procs.pop(jid, None)
            run_id = self._find_run(out or "", job["tag"]) if rc == 0 else None
            acceptance_error = None
            if rc == 0 and run_id:
                try:
                    run_dir = self.app.run_dir(run_id)
                    params = json.loads((run_dir / "params.json").read_text(encoding="utf-8"))
                    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                    mismatch = backtest_overrides_mismatch(params, job["request"])
                    if mismatch:
                        acceptance_error = f"回測結果成本與請求不符（{mismatch}），未接受結果"
                    elif not isinstance(summary, dict):
                        acceptance_error = "回測結果 summary 格式不正確，未接受結果"
                except (OSError, ValueError, TypeError, ApiError) as exc:
                    acceptance_error = f"回測結果檔案無法驗證（{type(exc).__name__}），未接受結果"
            with self._lock:
                if self._stopping and manual and self.state_path is not None and not (rc == 0 and run_id and not acceptance_error):
                    job.update(status="queued", check_result=True, started=None, message="服務已停止，重啟後續跑")
                elif self._stopping and self.state_path is None:
                    job.update(status="failed", message="平台已停止，回測已中斷；請重新提交")
                elif rc == 0 and run_id and acceptance_error is None:
                    job.update(status="done", run_id=run_id, message=(out or "").strip()[-2000:])
                else:
                    tail = "\n".join(((err or "") + "\n" + (out or "")).strip().splitlines()[-15:])
                    if rc == 0:
                        tail = acceptance_error or ("運行結束但找不到結果目錄。\n" + tail)
                    job.update(status="failed", message=tail or f"運行失敗（返回碼 {rc}）")
                if job["status"] != "queued":
                    job["finished"] = _now()
                    if manual:
                        self._expire_keys(job)
            if manual and self.state_path is not None:
                while True:
                    with self._lock:
                        try:
                            self._save()
                            break
                        except OSError:
                            if self._stopping:
                                # The preceding running receipt and the tagged result survive.
                                break
                    time.sleep(0.5)

    def _find_run(self, stdout: str, tag: str) -> str | None:
        m = re.search(r"已寫 (\S+?)（", stdout)
        cands = []
        if m:
            cands.append(Path(m.group(1)).name)
        if self.app.runs_dir.is_dir():
            cands += sorted(d.name for d in self.app.runs_dir.iterdir() if d.name.endswith("_" + tag))
        for c in cands:
            try:
                self.app.run_dir(c)
                return c
            except ApiError:
                continue
        return None

    def _register_proc(self, jid, proc):
        """Close the spawn/shutdown race: late children are reaped immediately."""
        with self._lock:
            if not self._stopping:
                self._procs[jid] = proc
                return
        self._signal(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._signal(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def _signal(self, proc, sig):
        try:
            if self.owner_fd is not None and self.runner is popen_runner:
                os.killpg(proc.pid, sig)
            elif sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()
        except OSError:
            pass

    def shutdown(self):
        with self._shutdown_lock:
            with self._lock:
                self._stopping = True
                procs = list(self._procs.values())
            for p in procs:
                self._signal(p, signal.SIGTERM)
            # terminate() is advisory; a long-running backtest must not keep the
            # menu-bar stop operation waiting indefinitely.
            for p in procs:
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._signal(p, signal.SIGKILL)
                    try:
                        p.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            for _ in self._threads:
                self._q.put(None)
            for thread in self._threads:
                thread.join(timeout=5)
