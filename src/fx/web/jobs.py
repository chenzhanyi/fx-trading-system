"""改參數重跑：校驗表單 → 組裝命令行 → 子進程跑 `python -m fx backtest`，最多同時 2 個，其餘排隊。

不傳 --holdout；終點晚於保留段起點的請求在到達子進程之前就被拒絕。
"""
from __future__ import annotations

import math
import json
import os
import queue
import re
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .api import ApiError, App
from ..backtest.costs import backtest_overrides_mismatch, validate_cost_value

RERUN_TFS = ["M5", "M15", "H1", "H4", "D1"]
OPTIMIZE_TFS = ["M1", *RERUN_TFS]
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


def validate(app: App, form: dict, *, strategy_factory=None, allowed_timeframes=RERUN_TFS) -> dict:
    """校驗表單並返回規整後的請求；任何不合規都拋 ApiError(400)。"""
    if not isinstance(form, dict):
        raise ApiError(400, "請求格式不對")
    key = form.get("strategy")
    if not isinstance(key, str) or (strategy_factory is None and key not in app.registry):
        raise ApiError(400, "未知策略")
    factory = strategy_factory or app.registry[key]
    symbol = app.check_symbol(form.get("symbol"))
    tf = form.get("tf")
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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def popen_runner(argv, env, cwd, on_start=None):
    proc = subprocess.Popen(argv, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")
    if on_start:
        on_start(proc)
    out, err = proc.communicate()
    return proc.returncode, out, err


class JobManager:
    def __init__(self, app: App, *, workers: int = 2, runner=popen_runner, env: dict | None = None,
                 python: str = sys.executable, cwd: Path = ROOT):
        self.app = app
        self.runner = runner
        self.python = python
        self.cwd = Path(cwd)
        self.env = {**os.environ, **(env or {}), "FX_RUNS_DIR": str(app.runs_dir),
                    "FX_DATA_DIR": str(app.data_dir), "PYTHONIOENCODING": "utf-8", "FX_WEB_BACKTEST": "1"}
        self.jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen] = {}
        self._stopping = False
        self._shutdown_lock = threading.Lock()
        self._threads = [threading.Thread(target=self._worker, daemon=True, name=f"rerun-{i}")
                         for i in range(workers)]
        for t in self._threads:
            t.start()

    def submit(self, form: dict) -> dict:
        req = validate(self.app, form)
        if req.get("base_run") is None:
            from ..data.config import settings
            bt = settings()["backtest"]
            req.setdefault("commission_usd_per_lot", bt.get("commission_usd_per_lot", 0.0))
            req.setdefault("trade_through_pips", bt.get("trade_through_pips", 0.0))
        return self.submit_validated(req)

    def submit_validated(self, req: dict, *, strategy_root: Path | None = None, tag: str | None = None,
                         entrypoint: str = "web") -> dict:
        jid = uuid.uuid4().hex[:8]
        tag = tag or f"web-{jid}"
        job = {"id": jid, "status": "queued", "created": _now(), "started": None, "finished": None,
               "request": req, "argv": build_argv(req, tag, self.python), "tag": tag,
               "entrypoint": entrypoint,
               "base_run": req["base_run"], "run_id": None, "message": ""}
        if strategy_root is not None:
            job["strategy_root"] = str(strategy_root)
        with self._lock:
            if self._stopping:
                raise ApiError(503, "平台正在停止，暫時不能提交任務")
            self.jobs[jid] = job
            self._order.append(jid)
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
                    job.update(status="failed", finished=_now(), message="平台已關閉，任務未運行")
                    continue
                job.update(status="running", started=_now())
            try:
                env = self.env
                if job.get("entrypoint"):
                    env = {**env, "FX_ENTRYPOINT": job["entrypoint"]}
                if "strategy_root" in job:
                    env = {**env, "FX_STRATEGIES_DIR": job["strategy_root"]}
                rc, out, err = self.runner(job["argv"], env, str(self.cwd),
                                           on_start=lambda p, j=jid: self._register_proc(j, p))
            except Exception as e:                      # 子進程起不來
                rc, out, err = -1, "", f"{type(e).__name__}: {e}"
            finally:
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
                if self._stopping:
                    job.update(status="failed", message="平台已停止，回測已中斷；請重新提交")
                elif rc == 0 and run_id and acceptance_error is None:
                    job.update(status="done", run_id=run_id, message=(out or "").strip()[-2000:])
                else:
                    tail = "\n".join(((err or "") + "\n" + (out or "")).strip().splitlines()[-15:])
                    if rc == 0:
                        tail = acceptance_error or ("運行結束但找不到結果目錄。\n" + tail)
                    job.update(status="failed", message=tail or f"運行失敗（返回碼 {rc}）")
                job["finished"] = _now()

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
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def shutdown(self):
        with self._shutdown_lock:
            with self._lock:
                self._stopping = True
                procs = list(self._procs.values())
            for p in procs:
                try:
                    p.terminate()
                except OSError:
                    pass
            # terminate() is advisory; a long-running backtest must not keep the
            # menu-bar stop operation waiting indefinitely.
            for p in procs:
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        p.kill()
                    except OSError:
                        pass
                    try:
                        p.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            for _ in self._threads:
                self._q.put(None)
            for thread in self._threads:
                thread.join(timeout=5)
