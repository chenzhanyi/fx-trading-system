"""分析平台的數據接口（與 HTTP 無關，便於測試）。

每個公開函數返回 (HTTP 狀態碼, 可轉 JSON 的對象)；出錯時對象為 {"error": 給用戶看的繁體中文說明}。
所有路徑參數先過白名單校驗，只會讀 runs_dir 與 data_dir 之內的文件。
"""
from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from ..backtest.segments import segment_range
from .bars import TF_SECONDS, TIMEFRAMES, BarStore

RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
SYMBOL_RE = re.compile(r"[A-Z0-9]{3,12}")
SEGMENT_LABEL = {"tune": "調參", "validate": "驗證", "holdout": "保留"}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def clean(x):
    """非有限浮點數 → None，numpy 標量 → Python 標量，遞歸處理。"""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {str(k): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, (np.floating, np.integer)):
        return clean(x.item())
    return x


def _ts(x) -> pd.Timestamp | None:
    if x is None:
        return None
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _sec(x) -> int | None:
    t = _ts(x)
    return None if t is None else int(t.value // 10**9)


@dataclass
class App:
    runs_dir: Path
    data_dir: Path
    segments: dict
    symbols: dict
    registry: dict
    load_errors: dict = field(default_factory=dict)      # 加載失敗的策略 → 原因
    _json_cache: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self):
        self.runs_dir = Path(self.runs_dir).resolve()
        self.data_dir = Path(self.data_dir).resolve()
        self.bars = BarStore(self.data_dir)

    # ── 基本量 ───────────────────────────────────────────
    @property
    def holdout_start(self) -> pd.Timestamp:
        return segment_range(self.segments, "holdout")[0]

    def run_dir(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
            raise ApiError(400, "回測編號格式不對")
        d = (self.runs_dir / run_id).resolve()
        if d.parent != self.runs_dir or not d.is_dir() or not (d / "params.json").is_file():
            raise ApiError(404, "找不到這次回測")
        return d

    def check_symbol(self, symbol) -> str:
        if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or symbol not in self.symbols:
            raise ApiError(400, "品種不在配置裡")
        return symbol

    @staticmethod
    def check_tf(tf) -> str:
        if tf not in TIMEFRAMES:
            raise ApiError(400, f"週期只能是 {'、'.join(TIMEFRAMES)}")
        return tf

    def load_json(self, path: Path):
        """帶 mtime 緩存的 JSON 讀取（成交明細可達數 MB）。"""
        st = path.stat()
        key = str(path)
        with self._lock:
            hit = self._json_cache.get(key)
            if hit and hit[0] == (st.st_mtime_ns, st.st_size):
                return hit[1]
        obj = clean(json.loads(path.read_text(encoding="utf-8")))
        with self._lock:
            if len(self._json_cache) > 64:
                self._json_cache.clear()
            self._json_cache[key] = ((st.st_mtime_ns, st.st_size), obj)
        return obj

    # ── 策略信息 ─────────────────────────────────────────
    def strategy_key(self, params: dict, run_id: str = "") -> str | None:
        k = params.get("strategy_key")
        if k in self.registry:
            return k
        for key, cls in self.registry.items():
            if cls.__name__ == params.get("strategy"):
                return key
        for key in self.registry:
            if f"_{key}_" in run_id:
                return key
        return None

    def strategy_info(self, key: str | None, sparams: dict | None = None) -> dict:
        if key is None:
            return {"key": None, "title": None, "params": sparams or {}, "param_labels": {},
                    "indicator_labels": {}, "overlays": []}
        cls = self.registry[key]
        try:
            inst = cls(**(sparams or {}))
        except Exception:                            # 舊參數已不被接受：照常顯示，只是不給默認疊加
            inst = None
        overlays = []
        fn = getattr(inst, "chart_overlays", None)
        if callable(fn):
            try:
                overlays = [o for o in (fn() or []) if isinstance(o, dict)]
            except Exception:
                overlays = []
        params = dict(getattr(inst, "params", None) or sparams or {})
        return {"key": key, "title": getattr(cls, "title", None) or key, "params": clean(params),
                "param_labels": dict(getattr(cls, "param_labels", {}) or {}),
                "indicator_labels": dict(getattr(cls, "indicator_labels", {}) or {}),
                "overlays": clean(overlays)}

    def segment_of(self, params: dict) -> dict:
        """這次回測落在哪一段：holdout 標記優先，其次命令行的 --segment，否則按區間判斷。"""
        if params.get("holdout"):
            return {"key": "holdout", "label": "保留", "holdout": True}
        seg = params.get("segment")
        if seg in SEGMENT_LABEL:
            return {"key": seg, "label": SEGMENT_LABEL[seg], "holdout": seg == "holdout"}
        s, e = _ts(params.get("start")), _ts(params.get("end"))
        hit = []
        for name in ("tune", "validate", "holdout"):
            a, b = segment_range(self.segments, name)
            if s is not None and e is not None and e > a and (b is None or s < b):
                hit.append(name)
        if not hit:
            return {"key": None, "label": "段外", "holdout": False}
        return {"key": "+".join(hit), "label": "＋".join(SEGMENT_LABEL[h] for h in hit),
                "holdout": "holdout" in hit}


# ── 接口 ────────────────────────────────────────────────
def meta(app: App) -> tuple[int, dict]:
    strategies = []
    for key in sorted(app.registry):
        info = app.strategy_info(key)
        strategies.append({k: info[k] for k in ("key", "title", "params", "param_labels")})
    return 200, {
        "timeframes": TIMEFRAMES, "rerun_timeframes": ["M5", "M15", "H1", "H4", "D1"],
        "symbols": {s: {"digits": v.get("digits"), "pip_size": v.get("pip_size")}
                    for s, v in app.symbols.items()},
        "holdout_start": app.holdout_start.isoformat(),
        "segments": {k: [str(_ts(a).date()) if a else None, str(_ts(b).date()) if b else None]
                     for k, (a, b) in ((k, app.segments[k]) for k in app.segments)},
        "strategies": strategies,
        "strategy_errors": dict(sorted(app.load_errors.items())),
    }


FREEZE_STATUSES = {"frozen", "unfrozen", "mismatch", "builtin"}


def _freeze_row(fz) -> dict | None:
    """回測時記下的策略凍結狀態（params.json 的 strategy_freeze）；舊回測沒有這一項 ⟹ None。"""
    if not isinstance(fz, dict) or fz.get("status") not in FREEZE_STATUSES:
        return None
    return {"status": fz["status"], "label": str(fz.get("label") or ""), "version": fz.get("version"),
            "sheet_sha256": fz.get("sheet_sha256"), "code_sha256": fz.get("code_sha256")}


def _run_row(app: App, d: Path) -> dict | None:
    try:
        params = app.load_json(d / "params.json")
    except (OSError, ValueError):
        return None
    summary = {}
    if (d / "summary.json").is_file():
        try:
            summary = app.load_json(d / "summary.json")
        except (OSError, ValueError):
            summary = {}
    key = app.strategy_key(params, d.name)
    info = app.strategy_info(key, params.get("strategy_params") or {})
    m = re.match(r"(\d{8})-(\d{6})", d.name)
    ran_at = (pd.Timestamp(f"{m.group(1)}T{m.group(2)}", tz="UTC").isoformat() if m else None)
    secs = sum(float(params.get(k) or 0) for k in ("load_seconds", "run_seconds")) or None
    return {
        "run_id": d.name, "strategy_key": key, "strategy_title": info["title"],
        "symbol": params.get("symbol"), "timeframe": params.get("timeframe"),
        "start": params.get("start"), "end": params.get("end"),
        "segment": app.segment_of(params), "holdout": bool(params.get("holdout")),
        "n_trades": summary.get("n_trades"), "win_rate": summary.get("win_rate"),
        "net_pnl_usd": summary.get("net_pnl_usd"), "max_drawdown_usd": summary.get("max_drawdown_usd"),
        "max_drawdown_pct": summary.get("max_drawdown_pct"),
        "strategy_params": params.get("strategy_params") or {}, "param_labels": info["param_labels"],
        "cost_model": params.get("cost_model"), "spread_pips": params.get("spread_pips"),
        "slippage_pips": params.get("slippage_pips"), "sizing": params.get("sizing"),
        "lots": params.get("lots"), "risk_pct": params.get("risk_pct"),
        "initial_balance": params.get("initial_balance"),
        "ran_at": ran_at, "elapsed_seconds": secs, "tag": params.get("tag"),
        "freeze": _freeze_row(params.get("strategy_freeze")),
    }


def list_runs(app: App) -> tuple[int, dict]:
    rows = []
    if app.runs_dir.is_dir():
        for d in sorted(app.runs_dir.iterdir(), reverse=True):
            if d.is_dir() and RUN_ID_RE.fullmatch(d.name) and (d / "params.json").is_file():
                r = _run_row(app, d)
                if r is not None:
                    rows.append(r)
    return 200, {"runs": rows}


def _groups(trades: list[dict]) -> dict:
    def agg(key_fn):
        g: dict = {}
        for t in trades:
            k = key_fn(t)
            r = g.setdefault(k, {"n": 0, "wins": 0, "pnl_usd": 0.0, "pnl_pips": 0.0, "cost_usd": 0.0})
            r["n"] += 1
            r["wins"] += 1 if (t.get("pnl_usd") or 0) > 0 else 0
            r["pnl_usd"] += t.get("pnl_usd") or 0.0
            r["pnl_pips"] += t.get("pnl_pips") or 0.0
            r["cost_usd"] += t.get("cost_usd") or 0.0
        for r in g.values():
            r["win_rate"] = r["wins"] / r["n"]
            r["avg_pnl_usd"] = r["pnl_usd"] / r["n"]
            r["avg_pnl_pips"] = r["pnl_pips"] / r["n"]
        return g

    return {"by_exit_reason": agg(lambda t: t.get("exit_reason") or ""),
            "by_direction": agg(lambda t: t.get("direction") or ""),
            "by_year": agg(lambda t: str(t.get("exit_time") or "")[:4])}


def run_detail(app: App, run_id: str) -> tuple[int, dict]:
    d = app.run_dir(run_id)
    params = app.load_json(d / "params.json")
    summary = app.load_json(d / "summary.json") if (d / "summary.json").is_file() else {}
    trades = app.load_json(d / "trades.json") if (d / "trades.json").is_file() else []
    key = app.strategy_key(params, d.name)
    info = app.strategy_info(key, params.get("strategy_params") or {})
    seg = app.segment_of(params)
    return 200, {"run_id": d.name, "params": params, "summary": summary, "groups": _groups(trades),
                 "strategy": info, "segment": seg, "holdout": bool(params.get("holdout")),
                 "rerun_allowed": key is not None}


def run_trades(app: App, run_id: str) -> tuple[int, dict]:
    d = app.run_dir(run_id)
    f = d / "trades.json"
    return 200, {"trades": app.load_json(f) if f.is_file() else []}


def run_rejects(app: App, run_id: str) -> tuple[int, dict]:
    d = app.run_dir(run_id)
    f = d / "rejects.json"
    return 200, {"rejects": app.load_json(f) if f.is_file() else []}


def run_orders(app: App, run_id: str) -> tuple[int, dict]:
    """掛單記錄（用了掛單的策略才有 orders.json；沒有就是空列表）。"""
    d = app.run_dir(run_id)
    f = d / "orders.json"
    return 200, {"orders": app.load_json(f) if f.is_file() else []}


_ARG_LABEL = {"from": "起點時間", "to": "終點時間", "limit": "根數"}


def _int_arg(q: dict, name: str, default=None) -> int | None:
    label = _ARG_LABEL.get(name, name)
    v = q.get(name)
    if v is None or v == "":
        if default is None:
            raise ApiError(400, f"缺少{label}")
        return default
    try:
        return int(float(v))
    except ValueError:
        raise ApiError(400, f"{label}應為數字") from None


def bars(app: App, q: dict) -> tuple[int, dict]:
    """K 線窗口。q: symbol, tf, from, to（UTC 秒，左閉右開）, 可選 run, limit, keep。

    保留段（holdout_start 起）的 K 線一律不給，除非 run 指向一次標了 holdout 的回測，
    且 K 線落在該回測的區間 [start, end] 之內。
    """
    symbol = app.check_symbol(q.get("symbol"))
    tf = app.check_tf(q.get("tf"))
    t_from, t_to = _int_arg(q, "from"), _int_arg(q, "to")
    if not t_from < t_to:
        raise ApiError(400, "起點須早於終點")
    keep = q.get("keep") or "end"
    if keep not in ("start", "end"):
        raise ApiError(400, "取數方向不對")
    limit = _int_arg(q, "limit", 5000)
    cutoff = _sec(app.holdout_start)
    run_lo = run_hi = None
    if q.get("run"):
        d = app.run_dir(q["run"])
        p = app.load_json(d / "params.json")
        if p.get("holdout"):
            run_lo, run_hi = _sec(p.get("start")), _sec(p.get("end"))
    if t_from >= cutoff and run_lo is None:
        raise ApiError(403, f"保留段（{app.holdout_start.date()} 起）的行情不在平台上顯示")

    def allow(ot, ct):
        ok = ct <= cutoff
        if run_lo is not None and run_hi is not None:
            ok = ok | ((ot >= run_lo) & (ct <= run_hi))
        return ok

    digits = int(app.symbols[symbol].get("digits") or 5)
    out = app.bars.window(tf, symbol, t_from, t_to, allow=allow, limit=limit, keep=keep, digits=digits)
    out.update({"symbol": symbol, "tf": tf, "tf_seconds": TF_SECONDS[tf],
                "data_start": app.bars.data_start(tf, symbol),
                "limit_end": max(cutoff, run_hi) if run_hi is not None else cutoff})
    return 200, out
