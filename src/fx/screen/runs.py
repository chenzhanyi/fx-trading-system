"""篩選用的單次回測：任務描述、結果緩存、多進程並行。

一次任務（RunSpec）自帶全部輸入（策略目錄與指紋、品種規格、區間、成本、手數、數據目錄、分段表），
所以可以原樣交給子進程；子進程不依賴主進程裡改過的任何全局狀態。

結果只留每筆成交的精簡欄位（時間、方向、手數、點數、美元），成績在主進程裡算。
緩存鍵 = 策略指紋（規則單、strategy.py）+ 系統代碼指紋 + 參數 + 區間 + 成本 + 手數 + 暖機天數
+ 所讀 M1 文件的大小與修改時間 + 本文件的指紋。驗證段的回測一律不緩存（cacheable=False）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from multiprocessing import get_context
from pathlib import Path

import pandas as pd

RUNNER_SHA = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


@dataclass(frozen=True)
class RunSpec:
    code: str
    code_dir: str
    sheet_sha256: str
    code_sha256: str
    deps_combined: str
    symbol: str
    spec: dict
    timeframe: str
    start: str
    end: str
    params: dict
    cost_mode: str
    spread_pips: float | None
    slippage_pips: float
    lots: float
    warmup_days: int
    data_dir: str
    segments: dict
    initial_balance: float
    cacheable: bool = True
    label: str = field(default="", compare=False)
    system_combined: str | None = None
    screen_authorization: dict | None = None
    audit_full_trades: bool = False
    audit_artifact_path: str | None = None
    include_trade_costs: bool = False

    def data_years(self) -> list[int]:
        warm = pd.Timestamp(self.start) - pd.Timedelta(days=self.warmup_days)
        last = pd.Timestamp(self.end) - pd.Timedelta(minutes=1)
        return list(range(warm.year, last.year + 1))

    def data_fingerprint(self) -> list:
        from ..data.store import m1_files
        out = []
        for f in m1_files(self.data_dir, self.symbol, self.data_years()):
            st = f.stat()
            out.append([int(f.stem) if f.stem.isdigit() else f.stem, st.st_size, st.st_mtime_ns])
        return out

    def key(self) -> str:
        obj = {k: v for k, v in asdict(self).items()
               if k not in ("label", "cacheable", "code_dir", "data_dir", "audit_artifact_path")}
        if self.screen_authorization is None:
            obj.pop("screen_authorization", None)
        if not self.audit_full_trades:
            obj.pop("audit_full_trades", None)
        if not self.include_trade_costs:
            obj.pop("include_trade_costs", None)
        obj["data"] = self.data_fingerprint()
        try:
            frozen = json.loads((Path(self.code_dir) / "凍結.json").read_text(encoding="utf-8"))
            binding = (frozen.get("current") or {}).get("cot_binding")
        except (OSError, ValueError, TypeError):
            binding = None
        if isinstance(binding, dict):
            obj["cot_identity"] = {"eligibility_manifest_sha256": binding.get("eligibility_manifest_sha256"),
                                   "requirements_sha256": binding.get("requirements_sha256"),
                                   "cot_data_manifest_sha256": binding.get("cot_data_manifest_sha256"),
                                   "cot_warmup_manifest_sha256": binding.get("cot_warmup_manifest_sha256")}
        obj["runner"] = RUNNER_SHA
        return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


# ── 子進程裡執行 ─────────────────────────────────────────
_M1_CACHE: dict = {}


def _read_m1(spec: RunSpec) -> pd.DataFrame:
    from ..data import store
    k = (spec.data_dir, spec.symbol, tuple(spec.data_years()), json.dumps(spec.data_fingerprint()))
    if k not in _M1_CACHE:
        _M1_CACHE.clear()                         # 只留一份，控制內存
        _M1_CACHE[k] = store.read_m1(Path(spec.data_dir), spec.symbol, years=spec.data_years())
    return _M1_CACHE[k]


def _closed_trade_costs(trades: list[dict]) -> dict | None:
    """Sum the engine's whole-position cost once, including every partial exit and charged commission."""
    from ..backtest.costs import validate_cost_value

    if not trades:
        return None
    try:
        total = math.fsum(validate_cost_value(t.get("cost_usd"), "cost_usd") for t in trades)
    except (ValueError, OverflowError):
        return None
    return {"n_trades": len(trades), "total_usd": total}


def execute(spec: RunSpec, *, market_workspace: Path | None = None) -> dict:
    """跑一次回測，返回精簡結果。策略文件的指紋與任務不符（篩選途中被改）⟹ 拋錯。"""
    from ..backtest import CostModel, Sizing, run_backtest
    from ..stratgen.sheet import file_sha256
    from ..strategies.loader import load_class

    code_dir = Path(spec.code_dir)
    if file_sha256(code_dir / "strategy.py") != spec.code_sha256:
        raise RuntimeError(f"{spec.code}：strategy.py 在篩選途中被改動，結果作廢")
    cls = load_class(code_dir)
    t0 = time.perf_counter()
    start, end = pd.Timestamp(spec.start), pd.Timestamp(spec.end)
    warm = start - pd.Timedelta(days=spec.warmup_days)
    options = dict(symbol=spec.symbol, spec=spec.spec, timeframe=spec.timeframe, start=start, end=end,
                   cost=CostModel(spec.cost_mode, spec.spread_pips, spec.slippage_pips),
                   sizing=Sizing("fixed", lots=spec.lots), initial_balance=spec.initial_balance,
                   segments=spec.segments)
    strategy = cls(**spec.params)
    if market_workspace is None:
        m1 = _read_m1(spec)
        m1 = m1[(m1["time"] >= warm) & (m1["time"] + pd.Timedelta(minutes=1) <= end)].reset_index(drop=True)
        if m1.empty:
            raise RuntimeError(f"{spec.symbol} 在 {spec.start} ~ {spec.end} 沒有 M1 數據")
        res = run_backtest(m1, strategy, holdout=None, **options)
    else:
        from ..backtest.disk_market import run_disk_backtest
        res, _ = run_disk_backtest(market_workspace, Path(spec.data_dir), strategy,
                                   warm=warm, **options)
    trades = [{"entry_time": pd.Timestamp(t["entry_time"]).isoformat(),
               "exit_time": pd.Timestamp(t["exit_time"]).isoformat(),
               "direction": t["direction"], "lots": float(t["lots"]),
               "size_factor": float(t.get("size_factor", 1.0)), "pnl_pips": float(t["pnl_pips"]),
               "pnl_usd": float(t["pnl_usd"]), "n_partials": len(t.get("partial_exits") or ()),
               "exit_reason": t["exit_reason"]} for t in res.trades]
    result = {"trades": trades, "n_rejects": len(res.rejects), "n_decisions": res.n_decisions,
              "seconds": time.perf_counter() - t0}
    if spec.include_trade_costs:
        # The bootstrap hashes each compact trade. Keep diagnostic evidence beside those rows.
        result["closed_trade_costs"] = _closed_trade_costs(res.trades)
    if res.trades and res.trades[-1].get("balance_depletion"):
        result["balance_depletion"] = res.trades[-1]["balance_depletion"]
    cot_evidence = strategy.cot_evidence() if callable(getattr(strategy, "cot_evidence", None)) else None
    if cot_evidence is not None:
        from ..stratgen.freeze import read_freeze
        from ..data.cot_context import validate_cot_evidence
        binding = ((read_freeze(code_dir) or {}).get("current") or {}).get("cot_binding")
        if not validate_cot_evidence(cot_evidence, binding):
            raise RuntimeError(f"{spec.code}：COT 逐決策來源證據不完整或與凍結契約不符")
        result["cot_evidence"] = cot_evidence
    else:
        from ..stratgen.freeze import read_freeze
        if ((read_freeze(code_dir) or {}).get("current") or {}).get("cot_binding") is not None:
            raise RuntimeError(f"{spec.code}：凍結要求 COT，但執行結果沒有 COT 使用證據")
    if spec.audit_full_trades:
        from .audit import make_trade_audit
        result["trade_audit"] = make_trade_audit(res.trades)
    return result


# ── 緩存 ────────────────────────────────────────────────
def _cache_file(cache_dir: Path, key: str) -> Path:
    return Path(cache_dir) / key[:2] / f"{key}.json"


def cache_get(cache_dir: Path | None, spec: RunSpec) -> dict | None:
    if cache_dir is None or not spec.cacheable or spec.audit_full_trades:
        return None
    f = _cache_file(cache_dir, spec.key())
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))["result"]
    except (ValueError, KeyError, OSError):
        return None


def cache_put(cache_dir: Path | None, spec: RunSpec, result: dict, *, key: str | None = None) -> None:
    if cache_dir is None or not spec.cacheable or spec.audit_full_trades:
        return
    f = _cache_file(cache_dir, spec.key() if key is None else key)
    f.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"spec": {k: v for k, v in asdict(spec).items() if k != "spec"}, "result": result},
                      ensure_ascii=False, default=str)
    fd, tmp = tempfile.mkstemp(dir=f.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.replace(tmp, f)


# ── 批量 ────────────────────────────────────────────────
def run_many(specs: list[RunSpec], *, workers: int = 1, cache_dir: Path | None = None,
             progress=print) -> list[dict]:
    """按順序返回結果。指定 Windows 工作站時逐項派發；本機沿用 workers 併行。"""
    worker = os.environ.get("FX_SCREEN_WORKER", "local")
    completed = 0
    assigned = "FX_SCREEN_WORKER" in os.environ

    def report():
        if assigned:
            event = {"completed": completed, "total": len(specs), "worker": worker}
            progress("@screen-progress " + json.dumps(event, separators=(",", ":")))

    if specs:
        report()
    out: list[dict | None] = [None] * len(specs)
    todo = []
    for i, s in enumerate(specs):
        hit = cache_get(cache_dir, s)
        if hit is not None:
            out[i] = {**hit, "cached": True}
            progress(f"    緩存命中：{s.label}")
            completed += 1
            report()
        else:
            todo.append(i)
    if not todo:
        return out

    def done(i, r, *, key=None):
        nonlocal completed
        cache_put(cache_dir, specs[i], r, key=key)
        out[i] = {**r, "cached": False}
        progress(f"    完成：{specs[i].label}（{r['seconds']:.0f} 秒，{len(r['trades'])} 筆）")
        completed += 1
        report()

    if worker != "local":
        from .remote import assigned_host, cancellation, run_remote
        host = assigned_host(worker)
        with cancellation() as stop:
            for i in todo:
                spec = specs[i]
                key = spec.key() if spec.cacheable and cache_dir is not None else None
                result = run_remote(host, spec, cancel_event=stop)
                if key is not None and spec.key() != key:
                    raise RuntimeError("篩選期間本機行情資料已變更")
                done(i, result, key=key)
    elif workers <= 1 or len(todo) == 1:
        for i in todo:
            done(i, execute(specs[i]))
    else:
        with ProcessPoolExecutor(max_workers=min(workers, len(todo)), mp_context=get_context("spawn")) as ex:
            futs = {ex.submit(execute, specs[i]): i for i in todo}
            for f in as_completed(futs):
                done(futs[f], f.result())
    return out
