"""分析平台的數據接口（與 HTTP 無關，便於測試）。

每個公開函數返回 (HTTP 狀態碼, 可轉 JSON 的對象)；出錯時對象為 {"error": 給用戶看的繁體中文說明}。
所有路徑參數先過白名單校驗，只會讀 runs_dir 與 data_dir 之內的文件。
"""
from __future__ import annotations

import json
import math
import re
import threading
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG

import numpy as np
import pandas as pd

from ..backtest.segments import segment_range
from ..backtest.compare_basis import derive_comparison_basis, compare_bases
from ..data.derived_snapshot import SnapshotBusy
from .bars import TF_SECONDS, TIMEFRAMES, BarStore

RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
SYMBOL_RE = re.compile(r"[A-Z0-9]{3,12}")
SEGMENT_LABEL = {"tune": "調參", "validate": "驗證", "holdout": "保留"}
RERUN_TFS = ["M1", "M5", "M15", "H1", "H4", "D1"]


def rerun_timeframes_for_sheet(declared: str | None) -> list[str]:
    """只在規則單指定 M1 時開放分鐘級單次回測，其他策略保留原有選項。"""
    return ["M1"] if declared == "M1" else [tf for tf in RERUN_TFS if tf != "M1"]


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


def _file_stat_signature(st) -> tuple[int, int, int, int, int]:
    """Detect rewrites and atomic replacements, including same-size files."""
    return (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)


class _MetadataCache:
    """列表每份文件只留最新解析結果，掃描時清理已移除的目錄。"""

    def __init__(self):
        self._entries = {}
        self._lock = threading.Lock()

    def read(self, path: Path, loader):
        for _ in range(2):
            st = path.stat()
            if not S_ISREG(st.st_mode):
                raise OSError(f"不是一般文件：{path.name}")
            signature = _file_stat_signature(st)
            with self._lock:
                hit = self._entries.get(path)
            if hit and hit[0] == signature:
                # 回應包含可變的巢狀參數，各請求各自持有一份。
                return deepcopy(hit[1])
            value = loader(path)
            if _file_stat_signature(path.stat()) == signature:
                with self._lock:
                    self._entries[path] = (signature, value)
                return deepcopy(value)
        raise OSError(f"讀取期間文件已變更：{path.name}")

    def retain_directories(self, directories: set[Path]):
        with self._lock:
            for path in list(self._entries):
                if path.parent not in directories:
                    del self._entries[path]


def _load_clean_json(path: Path):
    return clean(json.loads(path.read_text(encoding="utf-8")))


@dataclass
class App:
    runs_dir: Path
    data_dir: Path
    segments: dict
    symbols: dict
    registry: dict
    load_errors: dict = field(default_factory=dict)      # 加載失敗的策略 → 原因
    strategies_dir: Path | None = None                    # 篩選記錄所在；默認倉庫根 strategies/
    _json_cache: dict = field(default_factory=dict)
    _availability_cache: dict = field(default_factory=dict, init=False)
    _run_metadata: _MetadataCache = field(default_factory=_MetadataCache, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self):
        self.runs_dir = Path(self.runs_dir).resolve()
        self.data_dir = Path(self.data_dir).resolve()
        self.bars = BarStore(self.data_dir)
        if self.strategies_dir is None:
            from ..strategies.loader import STRATEGIES_DIR
            self.strategies_dir = STRATEGIES_DIR
        self.strategies_dir = Path(self.strategies_dir).resolve()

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
        """依文件 stat 簽名緩存 JSON 讀取（成交明細可達數 MB）。"""
        st = path.stat()
        signature = _file_stat_signature(st)
        key = str(path)
        with self._lock:
            hit = self._json_cache.get(key)
            if hit and hit[0] == signature:
                return hit[1]
        obj = _load_clean_json(path)
        with self._lock:
            if len(self._json_cache) > 64:
                self._json_cache.clear()
            self._json_cache[key] = (signature, obj)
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

    def rerun_timeframes(self, key: str) -> list[str]:
        return rerun_timeframes_for_sheet(_sheet_info(self.strategies_dir / key)["timeframe"])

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
        "timeframes": TIMEFRAMES, "rerun_timeframes": list(RERUN_TFS),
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
    """只重用檔案輸入，策略註冊表與分段按當前設定解讀。"""
    try:
        params = app._run_metadata.read(d / "params.json", _load_clean_json)
    except (OSError, ValueError):
        return None
    try:
        summary = app._run_metadata.read(d / "summary.json", _load_clean_json)
    except (OSError, ValueError):
        summary = {}
    key = app.strategy_key(params, d.name)
    info = app.strategy_info(key, params.get("strategy_params") or {})
    m = re.match(r"(\d{8})-(\d{6})", d.name)
    ran_at = (pd.Timestamp(f"{m.group(1)}T{m.group(2)}", tz="UTC").isoformat() if m else None)
    secs = sum(float(params.get(k) or 0) for k in ("load_seconds", "run_seconds")) or None
    return {
        "run_id": d.name, "strategy_key": key, "strategy_title": info["title"],
        "recorded_strategy_key": params.get("strategy_key"),
        "symbol": params.get("symbol"), "timeframe": params.get("timeframe"),
        "cross_symbol": params.get("cross_symbol") is True,
        "declared_symbol": params.get("declared_symbol") if params.get("cross_symbol") is True else None,
        "start": params.get("start"), "end": params.get("end"),
        "segment": app.segment_of(params), "holdout": bool(params.get("holdout")),
        "n_trades": summary.get("n_trades"), "win_rate": summary.get("win_rate"),
        "net_pnl_usd": summary.get("net_pnl_usd"), "max_drawdown_usd": summary.get("max_drawdown_usd"),
        "max_drawdown_pct": summary.get("max_drawdown_pct"),
        "strategy_params": params.get("strategy_params") or {}, "param_labels": info["param_labels"],
        "cost_model": params.get("cost_model"), "spread_pips": params.get("spread_pips"),
        "spread_floor_enabled": params.get("spread_floor_enabled"), "spread_floor_pips": params.get("spread_floor_pips"),
        "slippage_pips": params.get("slippage_pips"), "sizing": params.get("sizing"),
        "commission_usd_per_lot": params.get("commission_usd_per_lot"),
        "trade_through_pips": params.get("trade_through_pips"),
        "lots": params.get("lots"), "risk_pct": params.get("risk_pct"),
        "initial_balance": params.get("initial_balance"),
        "ran_at": ran_at, "elapsed_seconds": secs, "tag": params.get("tag"),
        "freeze": _freeze_row(params.get("strategy_freeze")),
    }


def run_availability(app: App, run_id: str) -> tuple[bool, str | None]:
    """判斷主回測詳情是否能載入；依文件簽名快取成功或穩定格式錯誤。"""
    try:
        d = app.run_dir(run_id)
        files = [d / name for name in ("params.json", "summary.json", "trades.json")]
        signatures = []
        cacheable = True
        for path in files:
            try:
                st = path.stat()
                signatures.append(_file_stat_signature(st))
            except FileNotFoundError:
                signatures.append(None)
            except OSError:
                # Let run_detail's is_file/read behavior determine whether an
                # optional artifact actually prevents the page from opening.
                cacheable = False
                signatures.append(None)
        signature = tuple(signatures)
        key = str(d)
    except ApiError as exc:
        reason = f"回測已刪除或不可用：{exc.message}" if exc.status == 404 else exc.message
        return False, reason
    except Exception:
        return False, "這次回測的記錄格式錯誤或無法讀取"

    if cacheable:
        with app._lock:
            cached = app._availability_cache.get(key)
            if cached and cached[0] == signature:
                return cached[1]

    try:
        run_detail(app, run_id)
        result = (True, None)
    except ApiError as exc:
        reason = f"回測已刪除或不可用：{exc.message}" if exc.status == 404 else exc.message
        return False, reason
    except ValueError:
        result = (False, "這次回測的記錄格式錯誤或無法讀取")
    except Exception:
        # I/O and unexpected failures may be transient; leave them uncached.
        return False, "這次回測的記錄格式錯誤或無法讀取"

    if cacheable:
        with app._lock:
            if len(app._availability_cache) > 64:
                app._availability_cache.clear()
            app._availability_cache[key] = (signature, result)
    return result


def list_runs(app: App) -> tuple[int, dict]:
    rows = []
    directories = set()
    if app.runs_dir.is_dir():
        for d in sorted(app.runs_dir.iterdir(), reverse=True):
            if d.is_dir() and RUN_ID_RE.fullmatch(d.name):
                r = _run_row(app, d)
                if r is not None:
                    directories.add(d)
                    rows.append(r)
    app._run_metadata.retain_directories(directories)
    return 200, {"runs": rows}


def saved_depletion(app: App, directory: Path, params, summary):
    """Read one requested ledger only when its summary predates the stop policy."""
    from ..backtest.simulation import BALANCE_POLICY, first_balance_depletion

    if summary.get("balance_depletion") or params.get("balance_policy") == BALANCE_POLICY:
        return summary.get("balance_depletion")
    ledger = directory / "trades.json"
    if ledger.is_file() and not ledger.is_symlink():
        return first_balance_depletion(app.load_json(ledger))
    return None


def compare_runs(app: App, ids) -> tuple[int, dict]:
    """Compare saved run bases. ids may be the query string's comma-separated value."""
    if isinstance(ids, str):
        ids = ids.split(",")
    if not isinstance(ids, (list, tuple)) or not all(isinstance(x, str) for x in ids) or not 2 <= len(ids) <= 4 or len(set(ids)) != len(ids):
        raise ApiError(400, "比較需選擇 2 至 4 次不同回測")
    bases = []
    depleted = []
    for run_id in ids:
        d = app.run_dir(run_id)
        params = app.load_json(d / "params.json")
        summary = app.load_json(d / "summary.json") if (d / "summary.json").is_file() else {}
        if saved_depletion(app, d, params, summary):
            depleted.append(run_id)
        bases.append(derive_comparison_basis(params, summary))
    result = compare_bases(bases)
    if depleted:
        result.update(status="reference_only", comparable=False, depleted_runs=depleted,
                      ui={"rank": False, "deltas": False, "overlay_default": False})
    return 200, {"run_ids": list(ids), **result}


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
    from ..backtest.simulation import first_balance_depletion

    d = app.run_dir(run_id)
    params = app.load_json(d / "params.json")
    summary = app.load_json(d / "summary.json") if (d / "summary.json").is_file() else {}
    trades = app.load_json(d / "trades.json") if (d / "trades.json").is_file() else []
    # 舊程式曾在已實現餘額耗盡後繼續交易。只提示原帳本中的證據，不改寫原成績。
    legacy = None if summary.get("balance_depletion") else first_balance_depletion(trades)
    key = app.strategy_key(params, d.name)
    info = app.strategy_info(key, params.get("strategy_params") or {})
    seg = app.segment_of(params)
    return 200, {"run_id": d.name, "params": params, "summary": summary, "comparison_basis": derive_comparison_basis(params, summary), "groups": _groups(trades),
                 "strategy": info, "segment": seg, "holdout": bool(params.get("holdout")),
                 "legacy_balance_depletion": legacy,
                 "rerun_allowed": key is not None, "rerun_timeframes": app.rerun_timeframes(key) if key else []}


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

    保留段（holdout_start 起）的 K 線一律不給，除非 run 指向一次標了 holdout、
    品種與請求相同的回測，且 K 線落在該回測的區間 [start, end] 之內。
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
        # 只授權該回測本身的品種；品種不符或記錄缺品種 ⟹ 等同沒給 run（2026-11-22 審計 A2）。
        # 週期不強制相同：同品種同區間換週期不增加資訊。
        if p.get("holdout") and p.get("symbol") == symbol:
            run_lo, run_hi = _sec(p.get("start")), _sec(p.get("end"))
    if t_from >= cutoff and run_lo is None:
        raise ApiError(403, f"保留段（{app.holdout_start.date()} 起）的行情不在平台上顯示")

    def allow(ot, ct):
        ok = ct <= cutoff
        if run_lo is not None and run_hi is not None:
            ok = ok | ((ot >= run_lo) & (ct <= run_hi))
        return ok

    digits = int(app.symbols[symbol].get("digits") or 5)
    try:
        out = app.bars.window(tf, symbol, t_from, t_to, allow=allow, limit=limit, keep=keep, digits=digits,
                              include_data_start=True)
    except SnapshotBusy as exc:
        raise ApiError(503, str(exc)) from exc
    out.update({"symbol": symbol, "tf": tf, "tf_seconds": TF_SECONDS[tf],
                "limit_end": max(cutoff, run_hi) if run_hi is not None else cutoff})
    return 200, out


# ── 策略篩選（只讀命令行 python -m fx screen 寫下的記錄）──────────
CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
GATE_IDS = ("1", "2", "3", "4", "5")


def _strategy_dirs(app: App) -> list[Path]:
    root = app.strategies_dir
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and CODE_RE.fullmatch(p.name)
                  and ((p / "strategy.py").is_file() or (p / "規則單.md").is_file()))


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _sheet_info(d: Path) -> dict:
    from ..stratgen.sheet import parse
    try:
        sh = parse(d / "規則單.md")
        return {"name": sh.info_value("名稱"), "symbol": sh.info_value("品種"), "timeframe": sh.info_value("判定週期")}
    except Exception:                                  # 規則單壞了也照樣列出
        return {"name": None, "symbol": None, "timeframe": None}


def _summary(app: App) -> dict | None:
    s = _read_json(app.strategies_dir / "_篩選總表.json")
    return s if isinstance(s, dict) else None


def _record_state(rec: dict | None, fz: dict) -> str:
    """none：沒篩選過；current：記錄對應當前凍結版本；stale：記錄是舊版本或文件改過之後的。"""
    if not rec:
        return "none"
    same = (fz.get("status") == "frozen" and rec.get("version") == fz.get("version")
            and rec.get("sheet_sha256") == fz.get("sheet_sha256") and rec.get("code_sha256") == fz.get("code_sha256"))
    return "current" if same else "stale"


def _corr_of(summary: dict | None, rec: dict | None) -> dict | None:
    if not summary or not rec:
        return None
    row = (summary.get("strategies") or {}).get(rec.get("code"))
    if not row or row.get("sheet_sha256") != rec.get("sheet_sha256") or row.get("code_sha256") != rec.get("code_sha256"):
        return None
    c = row.get("correlation")
    if not c and rec.get("passed"):
        return None
    return {"label": (c or {}).get("label") or row.get("result"), "kept": (c or {}).get("kept"),
            "with": (c or {}).get("with"), "corr": (c or {}).get("corr"), "summary_time": summary.get("generated_at")}


def _record_correlation(summary: dict | None, rec: dict | None) -> dict | None:
    if not isinstance(rec, dict):
        return None
    if rec.get("ruleset_id") == "two_round_v2":
        cohort = rec.get("cohort") or rec.get("correlation")
        if not isinstance(cohort, dict):
            return None
        status = cohort.get("status")
        return {"label": cohort.get("reason") or status, "kept": cohort.get("candidate"),
                "with": cohort.get("selected_by"), "corr": cohort.get("pearson"),
                "status": status, "cohort_id": cohort.get("cohort_id")}
    return _corr_of(summary, rec)


def _safe_gate(g: dict | None, gid: str) -> dict:
    """驗證段的數字只在門 5 真的跑過（通過或不通過）時給。"""
    if not isinstance(g, dict):
        return {"id": int(gid), "status": "unchecked"}
    if gid == "5" and g.get("status") not in ("pass", "fail"):
        return {"id": 5, "name": g.get("name"), "status": "unchecked"}
    return g


def _num(value, digits=1, signed=True):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{v:+.{digits}f}" if signed else f"{v:.{digits}f}"


def stop_reason(rec: dict) -> str | None:
    """篩選記錄停下的一句話原因（控制台計劃 P1-3），只讀記錄裡已有的數值，不重算。"""
    if not isinstance(rec, dict):
        return None
    if (rec.get("cohort") or {}).get("status") == "batch_cancelled":
        return "批次已取消，首輪統計已保留"
    if rec.get("passed"):
        return "全部通過"
    sid = rec.get("stopped_at")
    if sid is None:
        return None
    gate = (rec.get("gates") or {}).get(str(sid)) or {}
    name = {"1": "筆數", "A1": "A1", "2": "基準為正", "3": "成本壓力", "4": "參數鄰域", "5": "驗證段",
            "A2": "A2", "A3": "A3", "A4": "A4", "A5": "A5 驗證段"}.get(str(sid), str(sid))
    if str(sid) == "1" and rec.get("ruleset_id") == "two_round_v2":
        name = "門 1"   # 兩輪制 B 類門 1 同時看筆數與下界
    n, thr = gate.get("n_trades"), gate.get("threshold_trades", gate.get("threshold"))
    boot = gate.get("bootstrap") or {}
    if str(sid) in ("1", "A1"):
        if isinstance(n, (int, float)) and isinstance(thr, (int, float)) and n < thr:
            return f"{name}：{int(n)} 筆 < {int(thr)}"
        if isinstance(boot.get("lower_bound"), (int, float)):
            return f"{name}：期望下界 {_num(boot['lower_bound'])} 點（{int(n or 0)} 筆）"
        return f"{name}：未達門檻"
    if str(sid) == "2":
        return f"基準為正：每筆期望 {_num(gate.get('expectancy_pips'), 2)} 點"
    if str(sid) in ("3", "A2"):
        failed = [t.get("name") for t in gate.get("tiers") or gate.get("cases") or [] if t.get("passed") is False]
        return f"{'A2 ' if str(sid) == 'A2' else ''}成本壓力：{failed[0] if failed else '某檔成本'}下轉負"
    if str(sid) == "A3":
        if gate.get("after_best_trade_trim_expectancy_pips") is not None and gate["after_best_trade_trim_expectancy_pips"] <= 0:
            return f"A3：去掉最好 {gate.get('removed_best_trade_count')} 筆後轉負（{_num(gate['after_best_trade_trim_expectancy_pips'])} 點）"
        if gate.get("after_best_profit_year_expectancy_pips") is not None and gate["after_best_profit_year_expectancy_pips"] <= 0:
            return f"A3：去掉最好一年（{gate.get('best_profit_year')}）後轉負"
        if gate.get("positive_years_fraction") is not None:
            return f"A3：盈利年份 {gate.get('positive_years')}/{gate.get('years_with_trades')}"
        return "A3：年度或集中度未過"
    if str(sid) == "A5":
        if isinstance(n, (int, float)) and isinstance(thr, (int, float)) and n < thr:
            return f"{name}：{int(n)} 筆 < {int(thr)}"
        if isinstance(boot.get("lower_bound"), (int, float)):
            return f"{name}：期望下界 {_num(boot['lower_bound'])} 點（{int(n or 0)} 筆）"
        return f"{name}：未達門檻"
    if str(sid) == "4":
        return f"參數鄰域：正比例 {_num(gate.get('ratio') or gate.get('positive_ratio'), 2, False)}"
    if str(sid) in ("A4", "correlation"):
        return "相關性：與已通過策略重複"
    return f"停在{name}"


def _tune_reason():
    from ..screen.tune_gate import REASON
    return REASON


def _convert_reason():
    from ..screen.tune_gate import CONVERT_REASON
    return CONVERT_REASON


def _screen_history_summary(directory, freeze, record_state):
    from ..screen.legacy_history import archived_record
    from ..screen.legacy_review import last_disposition

    if freeze["status"] != "frozen" or record_state == "current":
        return {"archived": None, "legacy_disposition": None}
    disposition = last_disposition(directory, freeze)
    return {"archived": archived_record(directory, freeze),
            "legacy_disposition": disposition["status"] if disposition else None}


def screen_list(app: App) -> tuple[int, dict]:
    from ..screen.core import record_batch_status
    from ..screen.tune_gate import list_tune_reason_reader
    from ..stratgen.freeze import freeze_status
    cancellations = {}
    summary = _summary(app)
    tune_reason = list_tune_reason_reader()
    rows = []
    for d in _strategy_dirs(app):
        fz = freeze_status(d)
        rec = record_batch_status(d, _read_json(d / "篩選記錄.json"), cancellations=cancellations)
        rec = rec if isinstance(rec, dict) else None
        state = _record_state(rec, fz)
        info = _sheet_info(d)
        gates = [(_safe_gate((rec.get("gates") or {}).get(i), i)["status"] if rec else "not_run") for i in GATE_IDS]
        gate_statuses = ([g.get("status", "unchecked") for _, g in sorted((rec.get("gates") or {}).items())]
                         if rec else [])
        gate_results = ({key: {"status": value.get("status", "unchecked"), "name": value.get("name")}
                         for key, value in (rec.get("gates") or {}).items()} if rec else {})
        tune_why = None
        if fz["status"] == "frozen" and fz.get("version"):
            tune_why = tune_reason(d, fz["version"])
        rows.append({"code": d.name, **info, "tune_required": tune_why, "tune_excluded": tune_why is not None and tune_why not in (_tune_reason(), _convert_reason()),
                     "tune_convert": tune_why == _convert_reason(), "freeze": {"status": fz["status"], "label": fz["label"],
                                                        "version": fz.get("version")},
                     **_screen_history_summary(d, fz, state),
                     "record_state": state, "record_version": rec.get("version") if rec else None,
                     "gates": gates, "passed": bool(rec and rec.get("passed")),
                     "gate_statuses": gate_statuses,
                     "gate_results": gate_results,
                     "ruleset_id": rec.get("ruleset_id") if rec else None,
                     "first_round_passed": rec.get("first_round_passed") if rec else None,
                     "cohort_status": (rec.get("cohort") or rec.get("correlation") or {}).get("status") if rec else None,
                     "stopped_at": rec.get("stopped_at") if rec else None,
                     "stop_reason": stop_reason(rec) if rec else None,
                     "ruleset_label": (None if not rec else "兩輪制" if rec.get("ruleset_id") == "two_round_v2" else "舊五門"),
                     "correlation": _record_correlation(summary, rec) if state == "current" else None,
                     "screened_at": rec.get("screened_at") if rec else None})
    return 200, {"strategies": rows, "summary_time": (summary or {}).get("generated_at")}


def screen_detail(app: App, code: str) -> tuple[int, dict]:
    from ..screen.core import record_batch_status
    from ..stratgen.freeze import freeze_status
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        raise ApiError(400, "策略代號格式不對")
    d = (app.strategies_dir / code).resolve()
    if d.parent != app.strategies_dir or not d.is_dir():
        raise ApiError(404, "找不到這個策略")
    fz = freeze_status(d)
    rec = record_batch_status(d, _read_json(d / "篩選記錄.json"))
    rec = rec if isinstance(rec, dict) else None
    out = {"code": code, **_sheet_info(d), "freeze": {"status": fz["status"], "label": fz["label"],
                                                       "version": fz.get("version")},
           "record_state": _record_state(rec, fz), "record": None, "correlation": None}
    out.update(_screen_history_summary(d, fz, out["record_state"]))
    if rec:
        sys_sha = (rec.get("system_sha256") or {}).get("combined")
        keep = {k: rec.get(k) for k in ("code", "name", "version", "symbol", "timeframe", "screened_at",
                                        "elapsed_seconds", "run_seconds", "passed", "first_round_passed",
                                        "statistical_passed", "lineage",
                                        "candidate_passed", "ruleset_id", "rules_hash", "family_id", "family_n",
                                        "correlation", "cohort", "stopped_at",
                                        "ranges", "weighting", "config")}
        keep["system_sha256"] = sys_sha
        if rec.get("ruleset_id") == "two_round_v2" and rec.get("code") == code:
            from ..screen.diagnose import baseline_costs
            keep["baseline_costs"] = baseline_costs(rec)
        keep["history_chart"] = {"available": None, "endpoint": f"/api/screen/{code}/chart"}
        gate_rows = rec.get("gates") or {}
        keep["gates"] = {i: _safe_gate(g, i) for i, g in gate_rows.items()}
        gate5 = keep["gates"].get("5")
        if gate5 and gate5["status"] == "unchecked" and isinstance(keep.get("ranges"), dict):
            keep["ranges"] = {"tune": keep["ranges"].get("tune")}
        out["record"] = clean(keep)
        if out["record_state"] == "current":
            out["correlation"] = clean(_record_correlation(_summary(app), rec))
    return 200, out


def screen_chart(app: App, code: str) -> tuple[int, dict]:
    """Return strictly bounded, read-only screen history chart data."""
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        raise ApiError(400, "策略代號格式不對")
    from ..screen.chart_history import build_chart
    return 200, clean(build_chart(app, code))
