"""後台控制台的只讀接口：總覽、數據、策略庫、系統。

與 HTTP 無關，便於測試。全部只讀；唯一的寫是「重新計算數據質量統計」把結果寫進不入庫的緩存目錄
（只讀數據文件、不改數據）。路徑參數一律先過白名單，只讀 strategies_dir、data_dir、runs_dir 之內的文件。
"""
from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISLNK
from typing import Callable, Literal

import numpy as np
import pandas as pd
import yaml

from ..backtest.segments import segment_range
from .api import (CODE_RE, GATE_IDS, ApiError, App, _MetadataCache, _file_stat_signature, _record_state,
                  _safe_gate, _screen_history_summary, clean, rerun_timeframes_for_sheet)
from .bars import TIMEFRAMES

SEG_NAMES = ("tune", "validate", "holdout")
SEG_LABEL = {"tune": "調參段", "validate": "驗證段", "holdout": "保留段"}
ROADMAP_STATUS = {"done": "已完成", "in_progress": "進行中", "not_started": "未開始"}
SECRET_KEY_RE = re.compile(r"(key|token|secret|password|passwd|credential|auth)", re.I)

HOLDOUT_COLS = ["time", "strategy", "symbol", "timeframe", "start", "end"]
VALIDATION_COLS = ["time", "strategy", "version", "sheet_sha256", "code_sha256", "symbol", "timeframe", "start",
                   "end", "result"]

# 生成任務狀態分組（總覽的隊列卡片與「需要你處理」）
GEN_NEEDS_YOU = {"impl_blocked", "review_mismatch", "review_unclear", "engine_gap", "freezable"}
GEN_FAILED = {"sheet_failed", "impl_failed", "review_failed", "error", "interrupted", "quota"}

LIFECYCLE = {
    "sheet_only": "只有規則單", "load_error": "加載失敗", "mismatch": "與凍結版本不一致",
    "unfrozen": "有實現未凍結", "frozen": "已凍結未篩選", "historical": "有舊制判定",
    "pending_cohort": "待同批裁定", "redundant": "同批比較未入選", "batch_cancelled": "篩選批次已取消",
    "undecided": "篩選未有定論", "passed": "篩選通過", "eliminated": "篩選淘汰",
    "builtin": "內置示例",
}
LIFECYCLE_ORDER = list(LIFECYCLE)
LintMode = Literal["full", "cached", "skip"]

SAMPLE_NAME_RE = re.compile(r"[^/\\\x00]{1,160}\.md")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path):
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj


def _sheet_labels(path: Path) -> dict:
    from ..stratgen.sheet import parse
    sh = parse(path)
    return {"name": sh.info_value("名稱"), "symbol": sh.info_value("品種"),
            "timeframe": sh.info_value("判定週期"), "version": sh.version}


def _recorded_engine(receipt) -> str | None:
    deps = receipt.get("deps") if isinstance(receipt, dict) else None
    digest = deps.get("combined") if isinstance(deps, dict) else None
    return digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None


# ── 開發階段 ─────────────────────────────────────────────
def validate_roadmap(obj) -> list[str]:
    """roadmap.yaml 的格式錯誤（空列表 = 合格）。"""
    errs = []
    if not isinstance(obj, dict) or not isinstance(obj.get("stages"), list):
        return ["頂層要有 stages 列表"]
    st = obj["stages"]
    seen = []
    for i, s in enumerate(st, 1):
        where = f"第 {i} 項"
        if not isinstance(s, dict):
            errs.append(f"{where}不是鍵值表")
            continue
        n = s.get("stage")
        if not isinstance(n, int) or isinstance(n, bool):
            errs.append(f"{where}的 stage 要是整數")
        seen.append(n)
        for k in ("name", "note"):
            if not isinstance(s.get(k), str) or not s.get(k).strip():
                errs.append(f"{where}缺少 {k}（文字）")
        if s.get("status") not in ROADMAP_STATUS:
            errs.append(f"{where}的 status 只能是 {'、'.join(ROADMAP_STATUS)}")
        d = s.get("date")
        if d is not None and (not isinstance(d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)):
            errs.append(f"{where}的 date 要寫成 YYYY-MM-DD 字符串")
        extra = set(s) - {"stage", "name", "status", "note", "date"}
        if extra:
            errs.append(f"{where}有不認識的鍵：{'、'.join(sorted(map(str, extra)))}")
    if seen and seen != list(range(1, len(st) + 1)):
        errs.append("stage 要從 1 起按順序連續編號")
    if len(st) != 9:
        errs.append(f"規劃文檔第 13 節是 9 個階段，這裡有 {len(st)} 個")
    return errs


def load_roadmap(path: Path) -> dict:
    try:
        obj = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"stages": [], "errors": [f"找不到 {Path(path).name}"]}
    except (OSError, yaml.YAMLError) as e:
        return {"stages": [], "errors": [f"讀不了 {Path(path).name}：{type(e).__name__}"]}
    errs = validate_roadmap(obj)
    stages = []
    if isinstance(obj, dict) and isinstance(obj.get("stages"), list):
        for s in obj["stages"]:
            if isinstance(s, dict):
                stages.append({"stage": s.get("stage"), "name": str(s.get("name") or ""),
                               "status": s.get("status") if s.get("status") in ROADMAP_STATUS else "unknown",
                               "status_label": ROADMAP_STATUS.get(s.get("status"), "格式不對"),
                               "note": str(s.get("note") or ""), "date": s.get("date")})
    return {"stages": stages, "errors": errs}


# ── 使用記錄 ─────────────────────────────────────────────
def read_usage_log(path: Path, cols: list[str]) -> dict:
    """制表符分隔、# 開頭是說明行。只讀；文件不存在 ⟹ 空。"""
    path = Path(path)
    rows = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            f = line.split("\t")
            rows.append({c: (f[i] if i < len(f) else None) for i, c in enumerate(cols)})
    return {"file": path.name, "exists": path.is_file(), "count": len(rows), "rows": rows,
            "last": rows[-1] if rows else None}


# ── 數據清單 ─────────────────────────────────────────────
class DataInventory:
    """每個品種 × 週期的文件覆蓋、起止、根數、來源分佈與分段根數。按文件 (mtime, size) 緩存。"""

    def __init__(self, data_dir: Path, symbols: dict, segments: dict):
        self.data_dir = Path(data_dir)
        self.symbols = symbols
        self.segments = segments
        self.bounds = [(n, *segment_range(segments, n)) for n in SEG_NAMES if n in segments]
        self._cache: dict = {}
        self._lock = threading.Lock()

    def _file_summary(self, f: Path, tf: str, changes=(), *, generation="") -> dict | None:
        from ..data import derived, store
        try:
            paths = ([f] if f.is_file() else []) + list(changes)
            if changes and tf != "M1":
                year = int(f.stem)
                years = (year, year + 1) if tf in ("D1", "H4") else (year,)
                paths.extend(p for p in store.m1_files(self.data_dir, f.parent.name, years) if "-" not in p.stem)
            if not paths:
                return None
            stamps = [(str(p), p.stat()) for p in paths]
            st = max((v for _, v in stamps), key=lambda v: v.st_mtime_ns)
        except OSError:
            return None
        key = (str(f), generation, tuple((n, v.st_dev, v.st_ino, v.st_mtime_ns, v.st_size) for n, v in stamps))
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        tcol = "time" if tf == "M1" else "open_time"
        try:
            import pyarrow.parquet as pq
            if changes:
                if tf == "M1":
                    df = store.merge_parts(paths, [tcol, "source"])
                else:
                    df = derived.read_year(self.data_dir, f.parent.name, tf, int(f.stem), [tcol, "source"],
                                           directory=f.parent)
            else:
                with f.open("rb") as stream:
                    names = pq.read_schema(stream).names
                    stream.seek(0)
                    df = pd.read_parquet(stream, columns=[tcol] + (["source"] if "source" in names else []))
            t = pd.to_datetime(df[tcol], utc=True).sort_values()
            if t.isna().any():
                raise ValueError("缺少時間戳")
        except Exception:                              # 壞文件也照樣列出
            out = {"rows": None, "first": None, "last": None, "sources": {}, "seg_rows": {}, "error": True,
                   "mtime": st.st_mtime}
        else:
            v = t.to_numpy("datetime64[ns]").view("int64")
            seg = {}
            for name, a, b in self.bounds:
                lo = int(np.searchsorted(v, a.value, "left"))
                hi = len(v) if b is None else int(np.searchsorted(v, b.value, "left"))
                if hi > lo:
                    seg[name] = hi - lo
            out = {"rows": int(len(df)), "first": t.iloc[0].isoformat() if len(t) else None,
                   "last": t.iloc[-1].isoformat() if len(t) else None,
                   "sources": {str(k): int(n) for k, n in df["source"].value_counts().items()} if "source" in df else {},
                   "last_source": str(df.at[t.index[-1], "source"]) if len(t) and "source" in df else None,
                   "seg_rows": seg, "mtime": st.st_mtime}
        with self._lock:
            if len(self._cache) > 2048:
                self._cache.clear()
            self._cache[key] = out
        return out

    def summary(self, symbols=None) -> dict:
        from ..data import derived, store
        from ..data.derived_snapshot import SnapshotBusy

        def summarize(snapshot):
            sym = snapshot.symbol
            changes = [p for p in store.m1_files(self.data_dir, sym) if "-" in p.stem]
            tfs = {}
            for tf in TIMEFRAMES:
                d = snapshot.directory(tf)
                files = sorted(d.glob("[0-9][0-9][0-9][0-9].parquet")) if d.is_dir() else []
                if changes and (tf == "M1" or files):
                    files = sorted(set(files) | {d / (p.stem[:4] + ".parquet") for p in changes})
                years, rows, srcs, segs, firsts, lasts, mt, bad = [], 0, {}, {}, [], [], [], 0
                for f in files:
                    extra = [p for p in changes if p.stem.startswith(f.stem + "-") or
                             (tf in ("H4", "D1") and p.stem == f"{int(f.stem) + 1}-01")]
                    s = self._file_summary(f, tf, extra, generation="" if tf == "M1" else snapshot.generation)
                    if s is None:
                        continue
                    if not f.is_file() and tf in ("H4", "D1") and s.get("rows") == 0:
                        # 新年頭幾個小時可能全屬上一個紐約交易日。
                        continue
                    years.append(int(f.stem))
                    mt.append(s["mtime"])
                    if s.get("error") or not s.get("rows"):
                        bad += 1
                        continue
                    rows += s["rows"]
                    if s["first"]:
                        firsts.append(s["first"])
                        lasts.append((s["last"], s.get("last_source") or ""))
                    for k, n in s["sources"].items():
                        srcs[k] = srcs.get(k, 0) + n
                    for k, n in s["seg_rows"].items():
                        segs[k] = segs.get(k, 0) + n
                tfs[tf] = {"years": years, "files": len(years), "rows": rows if files else 0,
                           "first": min(firsts) if firsts else None, "last": max(lasts)[0] if lasts else None,
                           "last_source": max(lasts)[1] if lasts else None,
                           "sources": srcs, "segments": segs, "bad_files": bad,
                           "updated": _iso(max(mt)) if mt else None}
            return tfs

        selected = self.symbols if symbols is None else symbols
        try:
            return {sym: derived.read_snapshot(self.data_dir, sym, summarize, include_m1=True) for sym in selected}
        except SnapshotBusy as exc:
            raise ApiError(503, str(exc)) from exc


# ── 數據質量（後台任務 + 緩存）─────────────────────────────
class QualityJob:
    """用 fx.data.quality 現有的計算，按品種 × 年、品種 × 段統計缺口、點差、異常根數。

    只讀數據文件；結果寫到不入庫的緩存目錄。一次只跑一個；重啟平台後讀上次的緩存。
    """

    def __init__(self, data_dir: Path, symbols: dict | Callable[[], dict], segments: dict,
                 gap_minutes: int, cache_file: Path):
        self.data_dir = Path(data_dir)
        self._symbol_source = symbols
        self.segments = segments
        self.gap_minutes = int(gap_minutes)
        self.cache_file = Path(cache_file)
        self._lock = threading.Lock()
        self.state = "idle"
        self.started = self.finished = None
        self.error = None
        self.progress = ""
        self._thread = None

    @property
    def symbols(self):
        return self._symbol_source() if callable(self._symbol_source) else self._symbol_source

    def fingerprint(self, calendar=None, *, symbols=None) -> list:
        from ..data import history_calendar, store
        calendar = calendar or history_calendar.load()
        symbols = self.symbols if symbols is None else symbols
        out = [["sessions-v3", self.gap_minutes, calendar.digest, json.dumps(self.segments, sort_keys=True, default=str)]]
        for sym, spec in symbols.items():
            out.append([sym, spec.get("session"), spec.get("pip_size")])
            for f in store.m1_files(self.data_dir, sym):
                st = f.stat()
                out.append([f"{sym}/{f.name}", st.st_size, st.st_mtime_ns])
        return out

    def cached(self) -> dict | None:
        obj = _read_json(self.cache_file)
        return obj if isinstance(obj, dict) and "symbols" in obj else None

    def _unchanged(self, previous, fp, symbols):
        old = (previous or {}).get("fingerprint") or []
        if not isinstance(old, list) or old[:1] != fp[:1]:
            return []
        def inputs(rows, symbol):
            return [row for row in rows if row[0] == symbol or row[0].startswith(symbol + "/")]
        return [s for s in symbols if s in previous.get("symbols", {}) and inputs(old, s) == inputs(fp, s)]

    def status(self, with_result: bool = True) -> dict:
        with self._lock:
            st = {"state": self.state, "started": self.started, "finished": self.finished, "error": self.error,
                  "progress": self.progress}
        res = self.cached()
        st["computed_at"] = (res or {}).get("computed_at")
        symbols = self.symbols
        fp = self.fingerprint(symbols=symbols) if res else []
        st["stale"] = bool(res) and res.get("fingerprint") != fp
        if with_result:
            if st["stale"]:
                st["unchanged"] = self._unchanged(res, fp, symbols)
            st["result"] = res
        return st

    def trigger(self) -> dict:
        with self._lock:
            if self.state != "running":
                self.state, self.error, self.progress = "running", None, "準備中"
                self.started, self.finished = _now().isoformat(timespec="seconds"), None
                self._thread = threading.Thread(target=self._run, daemon=True, name="quality")
                self._thread.start()
        return self.status(with_result=False)

    def wait(self, timeout: float | None = None):
        t = self._thread
        if t is not None:
            t.join(timeout)

    def _run(self):
        try:
            from ..data.cot_live import _exclusive_file_lock
            # 控制台手動重檢與研究服務自動重檢共用同一份快取。
            with _exclusive_file_lock(self.cache_file.with_suffix(".lock")):
                res = self.compute()
                tmp = self.cache_file.with_name(self.cache_file.name + ".tmp")
                tmp.write_text(json.dumps(clean(res), ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.cache_file)
            with self._lock:
                self.state, self.progress = "idle", ""
        except Exception as e:                         # noqa: BLE001 - 報給頁面
            with self._lock:
                self.state, self.error = "failed", f"{type(e).__name__}: {e}"
        finally:
            with self._lock:
                self.finished = _now().isoformat(timespec="seconds")

    def compute(self) -> dict:
        from ..data import history_calendar, quality
        calendar = history_calendar.load()
        symbols = self.symbols
        fp = self.fingerprint(calendar, symbols=symbols)
        bounds = [(n, *segment_range(self.segments, n)) for n in SEG_NAMES if n in self.segments]
        out = {"computed_at": None, "gap_minutes": self.gap_minutes, "fingerprint": fp,
               "calendar_sha256": calendar.digest, "symbols": {}}

        def progress(sym, year):
            with self._lock:
                self.progress = f"{sym} {year}"

        previous = self.cached() or {}
        unchanged = self._unchanged(previous, fp, symbols)
        for sym, spec in symbols.items():
            if sym in unchanged:
                out["symbols"][sym] = previous["symbols"][sym]
                continue
            years, seg_acc, issues, audit = {}, {}, [], []
            pip = spec["pip_size"]
            for y, df, ys, bridge in quality.checked_years(
                    self.data_dir, sym, spec, self.gap_minutes, calendar, issues, audit, progress):
                ys["anomalies"] = ys["anomaly_rows"]
                years[str(y)] = ys
                t = pd.to_datetime(df["time"], utc=True)
                for name, a, b in bounds:
                    m = (t >= a) & ((t < b) if b is not None else True)
                    n = int(m.sum())
                    if not n:
                        continue
                    part = df[m.to_numpy()]
                    ps = ys
                    if n != len(df):
                        ps = quality.year_stats(part.reset_index(drop=True), spec, self.gap_minutes,
                                                calendar=calendar, symbol=sym)
                        if part["time"].min() == t.min():
                            ps["gaps"] += bridge[0]
                            ps["longest_gap_min"] = max(ps["longest_gap_min"], bridge[1])
                    acc = seg_acc.setdefault(name, {"rows": 0, "gaps": 0, "anomalies": 0, "longest_gap_min": 0,
                                                    "spreads": [], "sources": {}})
                    acc["rows"] += n
                    acc["gaps"] += ps["gaps"]
                    acc["anomalies"] += ps["anomaly_rows"]
                    acc["longest_gap_min"] = max(acc["longest_gap_min"], ps["longest_gap_min"])
                    acc["spreads"].append(((part["ask_close"] - part["bid_close"]) / pip).to_numpy("float32"))
                    for k, v in ps["sources"].items():
                        acc["sources"][k] = acc["sources"].get(k, 0) + v
            segs = {}
            for name, acc in seg_acc.items():
                s = np.concatenate(acc.pop("spreads"))
                acc["spread_median_pips"] = round(float(np.median(s)), 2)
                acc["spread_p95_pips"] = round(float(np.quantile(s, 0.95)), 2)
                segs[name] = acc
            issues.sort(key=lambda item: item["start"], reverse=True)
            out["symbols"][sym] = {"pip_size": pip, "years": years, "segments": segs, "issues": issues,
                                     "summary": quality.summarize(audit), "audit": audit}
        out["computed_at"] = _now().isoformat(timespec="seconds")
        return out


def _live_bind(bridge: dict) -> str:
    """頁面顯示這次會實際綁的地址。解析失敗時仍顯示配置原值。"""
    raw = str((bridge or {}).get("bind", "127.0.0.1"))
    try:
        from ..bridge.bindaddr import resolve_bind
        from ..bridge.httpd import ConfigError
        ip, _note = resolve_bind(raw)
        return ip
    except (ConfigError, OSError, ValueError):
        return raw


# ── 控制台 ───────────────────────────────────────────────
@dataclass
class Console:
    app: App
    gen: object = None                              # genflow.Flow（可為 None）
    roadmap_path: Path | None = None
    holdout_log: Path | None = None
    validation_log: Path | None = None
    template_path: Path | None = None
    cache_dir: Path | None = None
    settings: dict | None = None
    address: str = ""
    started_at: str = field(default_factory=lambda: _now().isoformat(timespec="seconds"))
    claude_bin: str | None = None
    git_root: Path | None = None
    live_dir: Path | None = None                    # 實時數據（MT4 接收端落盤處）
    bridge_state: Path | None = None                # 接收端狀態文件
    _lint_cache: dict = field(default_factory=dict)
    _sheet_metadata: _MetadataCache = field(default_factory=_MetadataCache, init=False)
    _ext_cache: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self):
        from ..data import config
        root = config.ROOT
        self.roadmap_path = Path(self.roadmap_path or root / "config" / "roadmap.yaml")
        self.holdout_log = Path(self.holdout_log or config.path("holdout_log"))
        self.validation_log = Path(self.validation_log or config.path("validation_log"))
        self.template_path = Path(self.template_path or root / "docs" / "策略生成" / "規則單模板.md")
        self.cache_dir = Path(self.cache_dir or root / ".cache" / "platform")
        self.git_root = Path(self.git_root or root)
        if self.live_dir is None or self.bridge_state is None:
            from ..bridge.httpd import paths_from_settings
            ld, bs = paths_from_settings(self.settings if self.settings is not None else config.settings(), root)
            self.live_dir = Path(self.live_dir or ld)
            self.bridge_state = Path(self.bridge_state or bs)
        if self.settings is None:
            self.settings = config.settings()
        q = (self.settings or {}).get("quality") or {}
        self.inventory = DataInventory(self.app.data_dir, self.app.symbols, self.app.segments)
        from ..bridge import collection
        from ..data.history_catalog import catalog
        from ..operations.history_updates import HistoryUpdates

        self._history_symbols = catalog(self.app.data_dir, self.app.symbols)
        self._history_paths = (collection.mac_collection_path(self.app.data_dir),
                               self.app.data_dir / "history_updates" / "selection.json")
        self._history_signature = None
        self.quality = QualityJob(self.app.data_dir, self._history_snapshot, self.app.segments,
                                  int(q.get("gap_minutes") or 30), self.cache_dir / "data_quality.json")
        self.history_updates = HistoryUpdates(self)

    def _history_snapshot(self, *, include=()) -> dict:
        """寫入時替換整份目錄，在途讀者保留舊版。研究服務也能看到另一行程新選的品種。"""
        from ..bridge.collection import stat_sig
        from ..operations.history_updates import linked_history_specs
        with self._lock:
            try:
                signature = tuple(stat_sig(path) for path in self._history_paths)
            except OSError:
                signature = None
            missing = any(s not in self._history_symbols for s in include)
            if signature is None or signature != self._history_signature or missing:
                self._history_symbols = linked_history_specs(self.app.data_dir, self._history_symbols, include=include)
                self._history_signature = signature
            return self._history_symbols

    @property
    def history_symbols(self) -> dict:
        return self._history_snapshot()

    # ── 共用 ─────────────────────────────────────────────
    def _cached(self, key: str, ttl: float, fn):
        with self._lock:
            hit = self._ext_cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        val = fn()
        with self._lock:
            self._ext_cache[key] = (time.monotonic(), val)
        return val

    def strategy_dir(self, code) -> Path:
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            raise ApiError(400, "策略代號格式不對")
        root = self.app.strategies_dir
        d = (root / code).resolve()
        if d.parent != root or not d.is_dir() or not ((d / "規則單.md").is_file() or (d / "strategy.py").is_file()):
            raise ApiError(404, "找不到這個策略")
        return d

    def _dirs(self) -> list[Path]:
        root = self.app.strategies_dir
        if not root.is_dir():
            return []
        return sorted(p for p in root.iterdir() if p.is_dir() and CODE_RE.fullmatch(p.name)
                      and ((p / "strategy.py").is_file() or (p / "規則單.md").is_file()))

    def _lint_signature(self, d: Path) -> tuple | None:
        from ..data.config import ROOT
        from ..stratgen.freeze import DEP_FILES, SIMULATION_FILE
        from ..stratgen.lint import VAGUE_FILE

        def identity(path):
            try:
                link = path.lstat()
                if S_ISLNK(link.st_mode):
                    return (_file_stat_signature(link), _file_stat_signature(path.stat()))
                return _file_stat_signature(link)
            except FileNotFoundError:
                return None
        try:
            # 來源/ 的新增與刪除會改變 S17。品種順序也會顯示在 S02 的錯誤說明。
            files = tuple((p.name, identity(p)) for p in sorted(d.iterdir()) if p.name == "來源" or p.is_file())
            return (files, tuple((f, identity(ROOT / f)) for f in (*DEP_FILES, SIMULATION_FILE)), identity(Path(VAGUE_FILE)),
                    deepcopy(tuple(self.app.symbols.items())))
        except OSError:
            return None

    def _lint(self, d: Path) -> dict:
        from ..stratgen.lint import lint
        try:
            return lint(d, symbols=self.app.symbols).as_dict()
        except Exception as e:                         # noqa: BLE001
            return {"ok": False, "crashed": f"{type(e).__name__}: {e}", "errors": [], "warnings": [],
                    "freezable": False, "not_freezable_reasons": ["格式檢查本身出錯"]}

    # ── 策略庫 ───────────────────────────────────────────
    def _runs_by_strategy(self, runs: list | None = None) -> dict:
        if runs is None:
            from .api import list_runs
            _, out = list_runs(self.app)
            runs = out["runs"]
        by = {}
        for r in runs:
            by.setdefault(r.get("strategy_key"), []).append(r)
        return by

    def _read_strategy(self, d: Path, runs_by: dict, *, lint_mode: LintMode = "full", detail: bool = False) -> dict:
        if lint_mode == "skip":
            return self._row(d, runs_by, None)
        for _ in range(2):
            with self._lock:
                hit = self._lint_cache.get(str(d))
            key = self._lint_signature(d) if hit or lint_mode == "full" else None
            matched = key is not None and hit is not None and hit[0] == key
            if lint_mode == "cached" and not matched:
                return {**self._row(d, runs_by, None), "lint_pending": True}
            if key is None:
                continue
            try:
                report = deepcopy(hit[1]) if matched else self._lint(d)
                row = self._row(d, runs_by, report)
                if detail:
                    row = self._strategy_detail(d, runs_by, row, report)
            except Exception:
                if self._lint_signature(d) != key:
                    continue
                raise
            # 凍結、格式檢查和詳情須屬同一次穩定讀取，才可回傳或存入快取。
            if self._lint_signature(d) == key:
                if not matched and not report.get("crashed"):
                    with self._lock:
                        self._lint_cache[str(d)] = (key, deepcopy(report))
                return row
        # 只標記這一行稍後重試，不拖垮整個策略庫或詳情頁；結果不進快取。
        return self._unstable_row(d, runs_by, detail=detail)

    def _unstable_row(self, d: Path, runs_by: dict, *, detail: bool = False) -> dict:
        note = f"策略 {d.name} 的資料正在更新，這一行稍後會自動重試"
        try:
            row = self._row(d, runs_by, None)
        except Exception:                               # noqa: BLE001
            row = {"code": d.name, "name": None, "symbol": None, "timeframe": None, "version": None,
                   "has_sheet": (d / "規則單.md").is_file(), "has_code": (d / "strategy.py").is_file(),
                   "load_error": None,
                   "freeze": {"status": "unfrozen", "label": "—", "version": None, "deps_changed": []},
                   "lint": None, "verify": None,
                   "screen": {"state": "none", "passed": False, "record_passed": None, "stopped_at": None,
                              "screened_at": None, "version": None},
                   "gen": None, "lifecycle": "unfrozen", "lifecycle_label": LIFECYCLE["unfrozen"],
                   "n_runs": len(runs_by.get(d.name) or []), "last_run": None}
        row = {**row, "lint": None, "lint_pending": True, "unstable": True, "unstable_note": note}
        if detail:
            try:
                row = self._strategy_detail(d, runs_by, row, None)
            except Exception:                           # noqa: BLE001
                row = {**row, "freeze_eligibility": {"eligible": False, "reasons": [], "version": None,
                                                     "sheet_sha256": None, "code_sha256": None},
                       "sheet": None, "params": [], "freeze_history": [], "engines": None,
                       "verify_record": None, "screen_record": None, "samples": [],
                       "runs": runs_by.get(d.name) or [], "lint_detail": None,
                       "commands": _commands(d.name)}
            row["freeze_eligibility"] = {**row["freeze_eligibility"], "eligible": False,
                                         "reasons": [*(row["freeze_eligibility"].get("reasons") or []), note]}
        return row

    def _row(self, d: Path, runs_by: dict, lint: dict | None) -> dict:
        from ..genflow import state as gst
        from ..screen.core import read_record
        from ..stratgen.freeze import freeze_status, read_verify
        code = d.name
        has_sheet, has_code = (d / "規則單.md").is_file(), (d / "strategy.py").is_file()
        info = {"name": None, "symbol": None, "timeframe": None, "version": None}
        if has_sheet:
            try:
                info = self._sheet_metadata.read(d / "規則單.md", _sheet_labels)
            except Exception:
                pass
        fz = freeze_status(d)
        freeze = {"status": fz["status"], "label": fz["label"], "version": fz.get("version"),
                  "deps_changed": fz.get("deps_changed") or []}
        for flag in ("simulation_unverified", "trades_conflict"):
            if fz.get(flag):
                freeze[flag] = True
        lint_row = None if lint is None else {
            "ok": lint.get("ok"), "freezable": lint.get("freezable"), "n_errors": len(lint.get("errors") or []),
            "n_warnings": len(lint.get("warnings") or []), "reasons": lint.get("not_freezable_reasons") or [],
            "crashed": lint.get("crashed")}
        vr = read_verify(d)
        verify = None
        if isinstance(vr, dict):
            verify = {"time": vr.get("time"), "n_trades": vr.get("n_trades"), "passed": vr.get("passed"),
                      "version": vr.get("version"),
                      "zero_trades": bool(vr.get("passed") and vr.get("n_trades") == 0),
                      "current": vr.get("sheet_sha256") == fz.get("sheet_sha256") and vr.get("code_sha256") == fz.get("code_sha256")}
        rec = read_record(d)
        rec = rec if isinstance(rec, dict) else None
        rstate = _record_state(rec, fz)
        history = _screen_history_summary(d, fz, rstate)
        rules_snapshot = (rec.get("rules_snapshot") or rec.get("rules") or {}) if rec else {}
        if not isinstance(rules_snapshot, dict):
            rules_snapshot = {}
        rules_config = rules_snapshot.get("config") or {}
        rules_revision = rules_snapshot.get("rules_revision")
        if rules_revision is None and isinstance(rules_config, dict):
            rules_revision = rules_config.get("rules_revision")
        if rules_revision is None and isinstance(rec, dict):
            rules_revision = rec.get("rules_revision")
        screen = {"state": rstate, "passed": bool(rec and rec.get("passed")),
                  # 記錄原值：未定論保持 None，詳情頁不可把它說成「不通過」。
                  "record_passed": rec.get("passed") if rec else None,
                  **history,
                  "cohort_status": ((rec.get("cohort") or rec.get("correlation") or {}).get("status") if rec else None),
                  "stopped_at": rec.get("stopped_at") if rec else None,
                  "screened_at": rec.get("screened_at") if rec else None,
                  "version": rec.get("version") if rec else None,
                  "ruleset_id": rec.get("ruleset_id") if rec else None,
                  "rules_revision": rules_revision,
                  "gates": ({str(k): {"name": (v or {}).get("name"), "status": (v or {}).get("status"), "passed": (v or {}).get("passed")}
                             for k, v in (rec.get("gates") or {}).items() if isinstance(v, dict)}
                            if rec and isinstance(rec.get("gates"), dict) else None)}
        gen = None
        gs = gst.read(d)
        if gs:
            review_issue = gst.review_freeze_issue(gs)
            invalid_freezable = gs.get("state") == "freezable" and bool(review_issue)
            effective_gen_state = "review_failed" if invalid_freezable else gs.get("state")
            qn = qr = 0
            if gs.get("state") in ("awaiting_ruling", "engine_gap"):
                try:
                    from ..genflow import questions as gq
                    q = gq.open_questions(d)
                    qn, qr = len(q), sum(1 for x in q if x["required"])
                except Exception:
                    pass
            gen = {"state": effective_gen_state,
                   "label": "抽查待核實" if invalid_freezable else gst.label(gs),
                   "updated": gs.get("updated"),
                   "questions": qn, "required": qr, "step": gs.get("running_step") or gs.get("queued_step"),
                   "queued_step": gs.get("queued_step"),
                   "state_note": review_issue if invalid_freezable else gs.get("state_note") or "",
                   "actions": {"freeze": gs.get("state") == "freezable" and review_issue is None}}
            origin = gs.get("origin")
            if isinstance(origin, dict) and origin.get("regeneration_source"):
                parent = origin.get("parent_code")
                if isinstance(parent, str) and CODE_RE.fullmatch(parent) and parent != code:
                    gen["regenerated_from"] = parent
            if gs.get("state") == "awaiting_ruling":
                gen["label"] = f"等裁定（{qn} 題，其中必答 {qr}）"
        runs = runs_by.get(code) or []
        err = self.app.load_errors.get(code)
        if not has_code:
            lc = "sheet_only"
        elif err:
            lc = "load_error"
        elif fz["status"] == "mismatch":
            lc = "mismatch"
        elif fz["status"] != "frozen":
            lc = "unfrozen"
        elif rstate == "current" and screen["cohort_status"] in ("pending_cohort", "redundant", "batch_cancelled"):
            lc = screen["cohort_status"]
        elif rstate == "current" and rec.get("passed") is True:
            lc = "passed"
        elif rstate == "current" and rec.get("passed") is False and screen["stopped_at"] is not None:
            lc = "eliminated"
        elif rstate == "current":
            lc = "undecided"
        elif history["archived"]:
            lc = "historical"
        else:
            lc = "frozen"
        lc_label = LIFECYCLE[lc]
        if lc == "eliminated" and screen["stopped_at"]:
            lc_label = f"停在門 {screen['stopped_at']}"
        elif lc == "passed" and screen["ruleset_id"] == "two_round_v2":
            lc_label = "首輪合格"
        row = {"code": code, **info, "has_sheet": has_sheet, "has_code": has_code, "load_error": err,
               "freeze": freeze, "lint": lint_row, "verify": verify, "screen": screen, "gen": gen,
               "lifecycle": lc, "lifecycle_label": lc_label, "n_runs": len(runs),
               "last_run": ({k: runs[0].get(k) for k in ("run_id", "ran_at", "symbol", "timeframe", "segment", "holdout")}
                            if runs else None)}
        return row

    def _builtin_rows(self, runs_by: dict) -> list[dict]:
        from ..strategies import BUILTIN
        out = []
        for key in sorted(BUILTIN):
            if key not in self.app.registry:
                continue
            cls = self.app.registry[key]
            runs = runs_by.get(key) or []
            out.append({"code": key, "name": getattr(cls, "title", None) or key, "symbol": None, "timeframe": None,
                        "version": None, "has_sheet": False, "has_code": True, "load_error": None, "builtin": True,
                        "freeze": {"status": "builtin", "label": "內置（不走凍結流程）", "version": None, "deps_changed": []},
                        "lint": None, "verify": None, "screen": {"state": "none", "passed": False, "stopped_at": None,
                                                                 "screened_at": None, "version": None},
                        "gen": None, "lifecycle": "builtin", "lifecycle_label": LIFECYCLE["builtin"],
                        "n_runs": len(runs),
                        "last_run": ({k: runs[0].get(k) for k in ("run_id", "ran_at", "symbol", "timeframe", "segment", "holdout")}
                                     if runs else None)})
        return out

    def strategies(self, runs: list | None = None, *, lint_mode: LintMode = "full") -> tuple[int, dict]:
        runs_by = self._runs_by_strategy(runs)
        directories = self._dirs()
        self._sheet_metadata.retain_directories(set(directories))
        rows = [self._read_strategy(d, runs_by, lint_mode=lint_mode) for d in directories]
        seen = {r["code"] for r in rows}
        for code, why in sorted(self.app.load_errors.items()):      # 目錄在別處、只剩錯誤記錄的
            if code not in seen and CODE_RE.fullmatch(code):
                rows.append({"code": code, "name": None, "symbol": None, "timeframe": None, "version": None,
                             "has_sheet": False, "has_code": True, "load_error": why,
                             "freeze": {"status": "unfrozen", "label": "—", "version": None, "deps_changed": []},
                             "lint": None, "verify": None, "screen": {"state": "none", "passed": False, "stopped_at": None,
                                                                      "screened_at": None, "version": None},
                             "gen": None, "lifecycle": "load_error", "lifecycle_label": LIFECYCLE["load_error"],
                             "n_runs": 0, "last_run": None})
        rows += self._builtin_rows(runs_by)
        counts = {k: 0 for k in LIFECYCLE_ORDER}
        for r in rows:
            counts[r["lifecycle"]] += 1
        result = {"strategies": rows, "lifecycle": [{"key": k, "label": LIFECYCLE[k], "n": counts[k]} for k in LIFECYCLE_ORDER]}
        if any(r.get("lint_pending") for r in rows):    # 預覽未檢查完，或某行讀取中變動：頁面稍後重取
            result["lint_pending"] = True
        return 200, result

    def strategy_detail(self, code: str) -> tuple[int, dict]:
        from ..strategies import BUILTIN
        from .strategy_results import strategy_runs, unavailable
        builtin = isinstance(code, str) and code in BUILTIN and code in self.app.registry
        d = None if builtin else self.strategy_dir(code)
        runs_by = {code: strategy_runs(self.app, code)}
        if builtin:
            row = self._builtin_rows(runs_by)
            row = next(r for r in row if r["code"] == code)
            return 200, {**row, "sheet": None, "params": [], "freeze_history": [], "verify_record": None,
                         "rerun_timeframes": rerun_timeframes_for_sheet(None),
                         "freeze_eligibility": {"eligible": False, "reasons": ["內置策略不支持凍結"], "version": None,
                                                 "sheet_sha256": None, "code_sha256": None},
                         "screen_record": None, "samples": [], "runs": runs_by.get(code) or [],
                         "results": unavailable(reason="內置示例沒有可核對的凍結版本。"),
                         "lint_detail": None, "commands": _commands(code, builtin=True)}
        try:
            out = self._read_strategy(d, runs_by, detail=True)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
            # Older or damaged receipts may also affect the common row projection.
            # Keep the detail page and its historical links available for inspection.
            out = self._unstable_row(d, runs_by, detail=True)
            out["unstable_note"] = "部分策略收據不完整，資料待確認。"
            out["results"] = unavailable(reason=out["unstable_note"])
        if "results" not in out:
            out["results"] = unavailable(reason="版本資料正在更新，待重新核對。")
        from ..stratgen.trial_symbol import cross_symbol_block
        blocks = {}
        for sym in getattr(self.app, "symbols", None) or {}:
            try:
                why = cross_symbol_block(d, sym)
            except Exception:                              # 只作提示；後端提交時還會再查一次
                why = None
            if why:
                blocks[sym] = why
        out["trial_blocks"] = blocks
        return 200, out

    def _strategy_detail(self, d: Path, runs_by: dict, row: dict, lint: dict) -> dict:
        from ..stratgen.engine_stamp import read_generation_engine
        from ..stratgen.freeze import freeze_eligibility, read_freeze, read_verify
        from ..stratgen.sheet import parse
        from .strategy_results import strategy_results
        code = d.name
        try:
            freeze_info = freeze_eligibility(d)
        except Exception as e:
            freeze_info = {"eligible": False, "reasons": [f"無法確認凍結資格：{type(e).__name__}"],
                           "version": None, "sheet_sha256": None, "code_sha256": None}
        if row.get("gen") and not row["gen"].get("actions", {}).get("freeze"):
            freeze_info["eligible"] = False
            reason = row["gen"].get("state_note") or "生成任務狀態尚不可凍結"
            if reason not in freeze_info["reasons"]:
                freeze_info["reasons"].append(reason)
        sheet_text = None
        params = []
        if row["has_sheet"]:
            try:
                sheet_text = (d / "規則單.md").read_text(encoding="utf-8", errors="replace")[:300_000]
            except OSError:
                sheet_text = None
            try:
                params = [{"name": p.name, "default": p.default_raw, "range": p.range_raw, "meaning": p.meaning,
                           "source": p.source_raw} for p in parse(d / "規則單.md").params]
            except Exception:
                params = []
        fz = read_freeze(d) or {}
        hist = []
        for h in (fz.get("history") or []) if isinstance(fz, dict) else []:
            if isinstance(h, dict):
                hist.append({"version": h.get("version"), "date": h.get("date"), "frozen_at": h.get("frozen_at"),
                             "sheet_sha256": h.get("sheet_sha256"), "code_sha256": h.get("code_sha256"),
                             "engine_sha256": _recorded_engine(h),
                             "verify_time": h.get("verify_time"),
                             "deps_confirmed": (h.get("deps_confirmed") or {}).get("verify_time")})
        vr = read_verify(d)
        verify_record = None
        if isinstance(vr, dict):
            dr = vr.get("data_range") or {}
            verify_record = {"time": vr.get("time"), "version": vr.get("version"), "passed": vr.get("passed"),
                             "n_trades": vr.get("n_trades"), "n_long": vr.get("n_long"), "n_short": vr.get("n_short"),
                             "exit_reasons": vr.get("exit_reasons") or [], "n_rejects": vr.get("n_rejects"),
                             "range": [dr.get("start"), dr.get("end")], "symbol": vr.get("symbol"),
                             "timeframe": vr.get("timeframe"), "zero_trades": bool(vr.get("passed") and vr.get("n_trades") == 0),
                             "current": bool((row.get("verify") or {}).get("current")),
                             "n_cuts": len(vr.get("truncation_cuts") or []),
                             "checks": [{"name": c.get("name"), "passed": c.get("passed"), "detail": c.get("detail")}
                                        for c in (vr.get("checks") or []) if isinstance(c, dict)]}
        current_freeze = fz.get("current") or {}
        engines = {"generation": read_generation_engine(d / "strategy.py"),
                   "frozen": _recorded_engine(current_freeze), "verified": _recorded_engine(vr)}
        rec = row["screen"]
        screen_record = None
        if rec["state"] != "none":
            if rec["ruleset_id"] == "two_round_v2":
                gates = [{"id": k, "name": g["name"], "status": g["status"]} for k, g in (rec["gates"] or {}).items()]
            else:
                gates = []
                for gid in GATE_IDS:
                    gate = _safe_gate((rec["gates"] or {}).get(gid), gid)
                    gates.append({"id": int(gid), "name": gate.get("name"), "status": gate.get("status")})
            screen_record = {"version": rec.get("version"), "screened_at": rec.get("screened_at"),
                             "passed": rec.get("record_passed"), "stopped_at": rec.get("stopped_at"),
                             "gates": gates}
        samples = []
        sd = d / "抽查"
        if sd.is_dir():
            for f in sorted(sd.glob("*.md"), reverse=True):
                if f.is_file() and SAMPLE_NAME_RE.fullmatch(f.name):
                    st = f.stat()
                    samples.append({"name": f.name, "size": st.st_size, "mtime": _iso(st.st_mtime)})
        return {**row, "freeze_eligibility": freeze_info, "sheet": sheet_text, "params": params, "freeze_history": hist,
                "rerun_timeframes": rerun_timeframes_for_sheet(row.get("timeframe")),
                "engines": engines,
                "verify_record": verify_record, "screen_record": screen_record, "samples": samples,
                "runs": runs_by.get(code) or [], "lint_detail": lint,
                "results": strategy_results(self.app, d, row, current_freeze, runs_by.get(code) or [], history=hist),
                "commands": _commands(code, symbol=row.get("symbol"), tf=row.get("timeframe"),
                                      verify_range=current_freeze.get("data_range")
                                      if row["freeze"]["status"] == "frozen" else None)}

    def sample_report(self, code: str, name: str) -> tuple[int, dict]:
        d = self.strategy_dir(code)
        if not isinstance(name, str) or not SAMPLE_NAME_RE.fullmatch(name) or ".." in name or name.startswith("."):
            raise ApiError(400, "報告名稱格式不對")
        sd = (d / "抽查").resolve()
        f = (sd / name).resolve()
        if f.parent != sd or not f.is_file():
            raise ApiError(404, "找不到這份抽查報告")
        return 200, {"code": d.name, "name": f.name, "text": f.read_text(encoding="utf-8", errors="replace")[:300_000]}

    # ── 數據 ─────────────────────────────────────────────
    def _segment_dates(self) -> dict:
        return {n: [str(a.date()), str(b.date()) if b is not None else None]
                for n, a, b in ((n, *segment_range(self.app.segments, n)) for n in SEG_NAMES if n in self.app.segments)}

    def data(self) -> tuple[int, dict]:
        from ..data import history_calendar
        from ..operations.cot_pull import read_pull_status
        from .data_health import archive_coverage, freshness

        symbols = self.history_symbols
        inventory = self.inventory.summary(symbols)
        now = _now()
        calendar = history_calendar.load()
        tracking = self.history_updates.snapshot(symbols=symbols)
        coverage = {}
        for sym, tfs in inventory.items():
            spec = symbols[sym]
            if not tracking["symbols"][sym]["enabled"]:
                coverage[sym] = archive_coverage(tfs)
            else:
                if spec.get("history_only"):
                    tfs = {"M1": tfs["M1"]}
                coverage[sym] = freshness(tfs, spec.get("session"), now, symbol=sym, calendar=calendar)
        pull = read_pull_status(self.git_root)
        steps = [{"id": step.get("id"), "state": step.get("state")}
                 for step in pull.get("steps") or () if isinstance(step, dict)]
        try:
            live_collection = self.live_collection()
        except Exception:  # noqa: BLE001 - 採集快照失敗不拖垮 /api/data
            live_collection = None
        return 200, {"symbols": {s: {"pip_size": v.get("pip_size"), "digits": v.get("digits"),
                                      "history_only": bool(v.get("history_only"))}
                                  for s, v in symbols.items()},
                     "segments": self._segment_dates(), "timeframes": TIMEFRAMES, "inventory": inventory,
                     "coverage": coverage, "tracking": tracking, "live_collection": live_collection,
                     "pull": {"state": pull.get("state"), "steps": steps},
                     "commands": [
                         {"cmd": "python -m fx import-archive", "what": "只從離線包新增整份缺失的年度檔，已有檔案不動"},
                         {"cmd": "python -m fx fetch-oanda", "what": "用 OANDA 補 2024-01-01 至今（續傳、可重跑）"},
                         {"cmd": "python -m fx build-derived", "what": "由 M1 合成 M5／M15／H1／H4／D1"},
                         {"cmd": "python -m fx quality-report", "what": "生成 reports/ 下的質量報告文件"},
                     ]}

    def quality_status(self) -> tuple[int, dict]:
        return 200, self.quality.status()

    def quality_trigger(self) -> tuple[int, dict]:
        return 202, self.quality.trigger()

    # ── 系統 ─────────────────────────────────────────────
    def git_info(self) -> dict:
        def run(*args, raw=False):
            # --no-optional-locks：不搶 .git/index.lock，免得撞上策略生成流程自己的 git 提交
            try:
                p = subprocess.run(["git", "--no-optional-locks", "-C", str(self.git_root), *args],
                                   capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                return None
            if p.returncode != 0:
                return None
            return p.stdout if raw else p.stdout.strip()
        head = run("log", "-1", "--format=%h%x1f%H%x1f%cI%x1f%s")
        if head is None:
            return {"available": False}
        short, full, when, subject = (head.split("\x1f") + [None] * 4)[:4]
        status = run("status", "--porcelain", "-z", raw=True) or ""
        changed, parts, i = [], status.split("\0"), 0
        while i < len(parts):
            ent = parts[i]
            i += 1
            if len(ent) < 4:
                continue
            changed.append({"code": ent[:2].strip() or "?", "path": ent[3:]})
            if ent[0] in "RC":                       # 改名／複製：下一段是原路徑
                i += 1
        branch = run("rev-parse", "--abbrev-ref", "HEAD")
        upstream = run("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        ahead = behind = None
        if upstream:
            lr = run("rev-list", "--left-right", "--count", "HEAD...@{u}")
            if lr and len(lr.split()) == 2:
                ahead, behind = (int(x) for x in lr.split())
        return {"available": True, "short": short, "hash": full, "time": when, "subject": subject,
                "branch": branch, "upstream": upstream, "ahead": ahead, "behind": behind,
                "dirty": bool(changed), "changed": changed[:40], "n_changed": len(changed)}

    def claude_version(self) -> dict:
        from ..genflow.flow import resolve_claude
        cfg_bin = self.claude_bin or ((self.settings or {}).get("gen") or {}).get("claude_bin") or "claude"
        path = resolve_claude(cfg_bin)
        if not path:
            return {"found": False, "configured": cfg_bin}
        try:
            p = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
            v = (p.stdout or p.stderr).strip().splitlines()
            ver = v[0][:120] if p.returncode == 0 and v else None
        except (OSError, subprocess.SubprocessError):
            ver = None
        return {"found": ver is not None, "configured": cfg_bin, "path": path, "version": ver}

    def engine_rules(self) -> str | None:
        try:
            text = self.template_path.read_text(encoding="utf-8")
        except OSError:
            return None
        lines = text.splitlines()
        try:
            i = next(n for n, ln in enumerate(lines) if ln.strip() == "## 引擎統一行為")
        except StopIteration:
            return None
        out = []
        for ln in lines[i + 1:]:
            if ln.startswith("## ") or ln.strip() == "---":
                break
            out.append(ln)
        return "\n".join(out).strip()

    def system(self) -> tuple[int, dict]:  # noqa: C901 - payload assembly
        from ..genflow import sandbox
        gen = None
        if self.gen is not None:
            c = self.gen.cfg
            provider = self.gen.provider
            gen = {"provider": provider, "model": c.codex_model if provider == "codex" else c.model,
                   "effort": c.codex_effort if provider == "codex" else c.effort, "max_parallel": c.max_parallel,
                   "timeout_minutes": c.timeout_minutes}
        return 200, {
            "git": self._cached("git", 10, self.git_info),
            "settings": redact(self.settings or {}),
            "settings_file": "config/settings.yaml",
            "gen_effective": gen,
            "screen_rules": screen_rules_view(),
            "usage": {"holdout": read_usage_log(self.holdout_log, HOLDOUT_COLS),
                      "validation": read_usage_log(self.validation_log, VALIDATION_COLS)},
            "service": {"started_at": self.started_at, "address": self.address,
                        "python": platform.python_version(), "python_path": sys.executable,
                        "platform": f"{platform.system()} {platform.release()}",
                        "claude": self._cached("claude", 300, self.claude_version),
                        "sandbox": sandbox.available(), "pid": os.getpid()},
            "engine_rules": self.engine_rules(),
        }

    # ── 輕量狀態（頂欄指示燈輪詢）───────────────────────────
    def gen_summary(self, *, with_tasks: bool = True) -> dict:
        if self.gen is None:
            return {"enabled": False}
        snapshot = getattr(self.gen, "status_snapshot", None)
        d = snapshot() if not with_tasks and callable(snapshot) else self.gen.list()
        tasks = d["tasks"]
        by = {}
        for t in tasks:
            by[t["state"]] = by.get(t["state"], 0) + 1
        awaiting = [t for t in tasks if t["state"] == "awaiting_ruling"]
        summary = {
            "enabled": True, "total": len(tasks), "running": by.get("running", 0), "queued": by.get("queued", 0),
            "awaiting": len(awaiting), "awaiting_questions": sum(t.get("questions") or 0 for t in awaiting),
            "awaiting_required": sum(t.get("required") or 0 for t in awaiting),
            "needs_you": sum(t["state"] in GEN_NEEDS_YOU or bool(t.get("recovery_hold")) for t in tasks),
            "freezable": by.get("freezable", 0),
            "failed": sum(by.get(s, 0) for s in GEN_FAILED), "frozen": by.get("frozen", 0),
            "paused": bool(d["queue"].get("paused")), "pause_reason": d["queue"].get("reason") or "",
            "max_parallel": d["queue"].get("max_parallel"), "by_state": by,
        }
        if "generation_service" in d:
            summary["generation_service"] = d["generation_service"]
        if with_tasks:
            summary["tasks"] = tasks
        return summary

    def status(self) -> tuple[int, dict]:
        g = self.gen_summary(with_tasks=False)
        q = self.quality.status(with_result=False)
        return 200, {"now": _now().isoformat(timespec="seconds"), "gen": g,
                     "quality": {"state": q["state"], "computed_at": q["computed_at"], "progress": q["progress"]},
                     "bridge": self.bridge_lamp()}

    # ── 實時數據（MT4 接收端）：只讀狀態文件和 data/live，不碰回測用的 K 線接口 ──────────
    def _collection_symbols(self) -> dict:
        from ..bridge.collection import merged_symbols
        return merged_symbols({**self.history_symbols, **self.app.symbols})

    def live_collection(self) -> dict:
        from ..bridge import collection
        from ..operations.history_updates import selection as history_selection
        base_map = ((self.settings or {}).get("bridge") or {}).get("symbol_map") or None
        hist_specs = {
            **{s: {**spec, "history_only": True} for s, spec in collection.CATALOG_SPECS.items()},
            **self.history_symbols,
        }
        try:
            hsel = history_selection(self.app.data_dir, hist_specs)
        except ValueError:
            hsel = {}
        return collection.snapshot(self.app.data_dir, base_symbol_map=base_map, history_selection=hsel)

    def set_history_tracking(self, symbol: str, enabled: bool) -> dict:
        """加入時同步訂閱行情。單獨暫停歷史下載不應切斷影子或現用的即時來源。"""
        from ..bridge.collection import CATALOG_SPECS

        if enabled is True and isinstance(symbol, str) and symbol in CATALOG_SPECS:
            if not self.live_collection()["by_symbol"][symbol]["enabled"]:
                result = self.set_live_collection(symbol, enabled=True)
                return {"symbol": symbol, "enabled": result["history_linked"], "live_enabled": True}
        return self.history_updates.toggle(symbol, enabled)

    def recent_quotes(self, q: dict) -> tuple[int, dict]:
        """設備回傳與正式收盤價的近況。僅可看最新視窗，不提供指定歷史區間或回測入口。"""
        from .history_preview import history_bars

        if set(q) != {"symbol"} or q["symbol"] not in self.history_symbols:
            raise ApiError(400, "請選擇已管理的歷史品種")
        return 200, history_bars(self, q["symbol"], now=_now())

    def set_live_collection(self, symbol: str, *, enabled: bool | None = None,
                            broker_symbol: str | None = None, disable_history: bool = False) -> dict:
        from ..bridge import collection
        base_map = ((self.settings or {}).get("bridge") or {}).get("symbol_map") or None
        updated = collection.set_symbol(
            self.app.data_dir,
            symbol,
            enabled=enabled,
            broker_symbol=broker_symbol,
            base_symbol_map=base_map,
        )
        history_linked = False
        if enabled is True or (enabled is False and disable_history):
            specs = self._history_snapshot(include=(symbol,))
            if (specs.get(symbol) or {}).get("oanda_instrument"):
                self.history_updates.toggle(symbol, enabled)
                history_linked = True
        snap = self.live_collection()
        return {
            **snap,
            "symbol": updated["symbol"],
            "enabled": updated["enabled"],
            "broker_symbol": updated["broker_symbol"],
            "history_linked": history_linked,
        }

    def bridge_view(self) -> dict:
        from ..bridge.status import load_view
        ws_map = ((self.settings or {}).get("bridge") or {}).get("source_workstations")
        return load_view(self.bridge_state, self._collection_symbols(), source_workstations=ws_map)

    def bridge_lamp(self) -> dict:
        v = self.bridge_view()
        return {"level": v["level"], "running": v["running"],
                "sources": [{"id": s["id"], "workstation": s.get("workstation"), "server": s["server"],
                             "instance": s.get("instance"), "state": s["state"],
                             "state_label": s["state_label"], "session_status": s["session_status"]}
                            for s in v["sources"]]}

    def live(self) -> tuple[int, dict]:
        v = self.bridge_view()
        b = (self.settings or {}).get("bridge") or {}
        listen = v.get("listen") if v.get("running") else None
        listen_target = str(listen).partition("://")[2] if listen else ""
        active_bind = listen_target.rsplit(":", 1)[0].strip("[]") if listen_target else None
        v["settings"] = {"bind": active_bind or _live_bind(b), "bind_configured": b.get("bind", "127.0.0.1"),
                         "bind_active": bool(active_bind), "port": b.get("port"),
                         "symbol_map": b.get("symbol_map") or {}, "heartbeat_s": b.get("heartbeat_s")}
        v["commands"] = [
            {"cmd": "python -m fx bridge", "what": "啟動接收端（默認只綁本機；局域網要在 settings.yaml 的 bridge 段寫本機 IP 並配置令牌）"},
            {"cmd": "python -m fx bridge status", "what": "在終端機看接收端狀態"},
            {"cmd": "python -m fx bridge sim --hours 3 --speed 60", "what": "沒有 MT4 時用模擬 EA 測通（只讀 2023 年及以前的歷史數據）"},
        ]
        v["pip"] = {k: (s or {}).get("pip_size") for k, s in self._collection_symbols().items()}
        v["collection"] = self.live_collection()
        return 200, v

    def live_bars(self, q: dict) -> tuple[int, dict]:
        from ..bridge.livestore import SOURCE_RE, LiveStore
        syms = self._collection_symbols()
        src, sym = q.get("source") or "", q.get("symbol") or ""
        if not SOURCE_RE.fullmatch(src) or sym not in syms:
            raise ApiError(400, "來源或品種不對")
        try:
            minutes = int(q.get("minutes") or 120)
        except ValueError:
            raise ApiError(400, "minutes 應是整數") from None
        minutes = max(10, min(minutes, 24 * 60))
        store = LiveStore(self.live_dir)
        if src not in store.sources():
            raise ApiError(404, "沒有這個來源的實時數據")
        # 以最後一根為準往前取（EA 停了也看得到停之前的走勢）；最多往回找 3 天
        now = pd.Timestamp(_now())
        df = store.read(src, sym, start=now - pd.Timedelta(days=3))
        if len(df):
            df = df[df["time"] > df["time"].max() - pd.Timedelta(minutes=minutes)]
        bars = [{"time": int(t.timestamp()), "open": o, "high": h, "low": lo, "close": c, "spread": sp, "backfill": bool(bf)}
                for t, o, h, lo, c, sp, bf in zip(df["time"], df["bid_open"], df["bid_high"], df["bid_low"], df["bid_close"],
                                                  df["spread_close"], df["backfill"])]
        digits = df["digits"].iloc[-1] if len(df) else syms[sym].get("digits")
        return 200, {"source": src, "symbol": sym, "minutes": minutes, "price": "bid", "bars": bars,
                     "digits": 5 if digits is None else int(digits)}

    # ── 總覽 ─────────────────────────────────────────────
    def overview(self) -> tuple[int, dict]:
        from .api import list_runs
        road = load_roadmap(self.roadmap_path)
        inv = self.inventory.summary()
        now = _now()
        data = {}
        for sym, tfs in inv.items():
            m1 = tfs.get("M1") or {}
            last = m1.get("last")
            age = (now - pd.Timestamp(last).to_pydatetime()).total_seconds() if last else None
            data[sym] = {"first": m1.get("first"), "last": last, "last_age_seconds": age, "updated": m1.get("updated"),
                         "rows": m1.get("rows"), "segments": m1.get("segments") or {}, "sources": m1.get("sources") or {},
                         "derived_ok": all((tfs.get(tf) or {}).get("files") for tf in TIMEFRAMES if tf != "M1")}
        _, runs = list_runs(self.app)
        _, srows = self.strategies(runs["runs"], lint_mode="skip")
        rows = srows["strategies"]
        gen = self.gen_summary()
        tasks = gen.pop("tasks", []) if gen.get("enabled") else []
        recent_runs = [{k: r.get(k) for k in ("run_id", "ran_at", "strategy_key", "strategy_title", "symbol", "timeframe",
                                               "segment", "holdout", "n_trades", "net_pnl_usd", "freeze")}
                       for r in runs["runs"][:5]]
        screens = sorted((r for r in rows if r["screen"]["screened_at"]), key=lambda r: r["screen"]["screened_at"], reverse=True)[:5]
        recent_screens = [{"code": r["code"], "name": r["name"], "screened_at": r["screen"]["screened_at"],
                           "passed": r["screen"]["passed"], "stopped_at": r["screen"]["stopped_at"],
                           "state": r["screen"]["state"], "version": r["screen"].get("version"),
                           "ruleset_id": r["screen"].get("ruleset_id"), "rules_revision": r["screen"].get("rules_revision"),
                           "gates": r["screen"].get("gates")}
                          for r in screens]
        recent_gen = [{"code": t["code"], "name": t["name"], "state": t["state"], "state_label": t["state_label"],
                       "updated": t["updated"]} for t in sorted(tasks, key=lambda t: t.get("updated") or "", reverse=True)[:5]]
        hl = read_usage_log(self.holdout_log, HOLDOUT_COLS)
        vl = read_usage_log(self.validation_log, VALIDATION_COLS)
        usage = {"holdout": {"count": hl["count"], "last": hl["last"]}, "validation": {"count": vl["count"], "last": vl["last"]}}
        qs = self.quality.status(with_result=False)
        bv = self.bridge_view()
        live = {"running": bv["running"], "level": bv["level"], "start_cmd": bv["start_cmd"],
                "sources": [{"id": s["id"], "workstation": s.get("workstation"), "server": s["server"],
                             "instance": s.get("instance"),
                             "state": s["state"], "state_label": s["state_label"],
                             "session_status": s["session_status"],
                             "offset": s["offset"].get("label"), "age_s": s["age_s"],
                             "symbols": [{k: x.get(k) for k in ("symbol", "level", "note", "session_status", "last_bar", "delay_now_s", "spread_now")}
                                         | {"today": {k: (x.get("today") or {}).get(k) for k in
                                                      ("bars", "live", "backfill", "gap_open", "spread_close_median")}}
                                         for x in s["symbols"]]} for s in bv["sources"]]}
        return 200, {
            "now": now.isoformat(timespec="seconds"), "roadmap": road, "live": live, "data": data, "segments": self._segment_dates(),
            "strategies": {"total": len(rows), "lifecycle": srows["lifecycle"]},
            "gen": gen, "recent": {"runs": recent_runs, "screens": recent_screens, "gen": recent_gen},
            "usage": usage, "quality": {"computed_at": qs["computed_at"], "stale": qs["stale"], "state": qs["state"]},
            "attention": sorted(dedupe_attention(attention(rows, gen, road, data, usage, qs) + bv["attention"]),
                                key=lambda x: {"fault": 0, "warn": 1, "info": 2}[x["level"]]),
        }


def dedupe_attention(items: list[dict]) -> list[dict]:
    """同一句提醒（例如兩個來源各報一次的同一差異）只留一條（控制台計劃 P1-1）。"""
    seen, out = set(), []
    for item in items:
        key = (item.get("level"), item.get("text"), item.get("detail"))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def attention(rows: list, gen: dict, road: dict, data: dict, usage: dict, qs: dict) -> list[dict]:
    """需要用戶處理或知道的事項。level：fault（異常）> warn（要你處理）> info（知道一下）。"""
    out = []

    def add(level, text, href, detail=""):
        out.append({"level": level, "text": text, "href": href, "detail": detail})
    if gen.get("enabled"):
        if gen["paused"]:
            add("fault", "生成隊列已暫停", "#/gen", gen.get("pause_reason") or "額度用盡；到策略生成頁點「恢復隊列」")
        if gen["awaiting"]:
            add("warn", f"{gen['awaiting']} 個策略等你裁定", "#/gen",
                f"共 {gen['awaiting_questions']} 題，其中必答 {gen['awaiting_required']} 題")
        st = gen.get("by_state") or {}
        if st.get("freezable"):
            add("warn", f"{st['freezable']} 個策略可以凍結", "#/gen", "抽查全過，等你決定是否凍結")
        nb = sum(st.get(s, 0) for s in ("impl_blocked", "review_mismatch", "review_unclear", "engine_gap"))
        if nb:
            add("warn", f"{nb} 條生成任務停下來等你補充裁定", "#/gen", "實現受阻、抽查不符、抽查發現規則含糊或引擎做不到")
        if gen["failed"]:
            add("warn", f"{gen['failed']} 條生成任務失敗或中斷", "#/gen", "可在詳情頁重跑那一步")
    for r in rows:
        if r["lifecycle"] == "load_error":
            add("fault", f"策略 {r['code']} 加載失敗", f"#/strategies/{r['code']}", r.get("load_error") or "")
        elif r["lifecycle"] == "mismatch":
            add("fault", f"策略 {r['code']} 與凍結版本不一致", f"#/strategies/{r['code']}", "改動須升版本、重新校驗並凍結")
        elif r["freeze"].get("deps_changed"):
            add("warn", f"策略 {r['code']} 凍結後系統代碼改過", f"#/strategies/{r['code']}",
                "跑一次 verify 確認成交不變")
        if r["screen"]["state"] == "stale" and r["lifecycle"] not in ("mismatch", "load_error"):
            add("info", f"策略 {r['code']} 的篩選記錄是舊版本的", f"#/screen/{r['code']}", "需要重新篩選")
    for e in road.get("errors") or []:
        add("fault", "開發階段文件格式不對", "#/", e)
        break
    if usage["holdout"]["count"]:
        add("info", f"保留段已動用 {usage['holdout']['count']} 次", "#/system", "保留段應到最後才用一次")
    stale_syms = [(sym, int(d["last_age_seconds"] // 86400)) for sym, d in data.items()
                  if d["last_age_seconds"] is not None and d["last_age_seconds"] > 7 * 86400]
    if stale_syms:   # 合成一條（控制台計劃 P1-1）
        days = max(n for _, n in stale_syms)
        add("info", f"{'、'.join(sym for sym, _ in stale_syms)} 歷史數據停在 {days} 天前", "#/data",
            "按菜單欄或數據頁的「更新行情與 COT」補齊")
    for sym, d in data.items():
        if d["rows"] and not d["derived_ok"]:
            add("warn", f"{sym} 缺少合成週期", "#/data", "運行 python -m fx build-derived")
    if not qs.get("computed_at"):
        add("info", "數據質量統計還沒算過", "#/data", "到數據頁點「重新計算」")
    elif qs.get("stale"):
        add("info", "數據文件變了，質量統計是舊的", "#/data", "到數據頁點「重新計算」")
    order = {"fault": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda x: order[x["level"]])


def _commands(code: str, *, symbol: str | None = None, tf: str | None = None, builtin: bool = False,
              verify_range: dict | None = None) -> list[dict]:
    if builtin:
        return [{"cmd": f"python -m fx backtest --strategy {code} --segment tune", "what": "在調參段跑一次回測"}]
    bt = f"python -m fx backtest --strategy {code} --segment tune"
    if symbol and re.fullmatch(r"[A-Z0-9]{3,12}", symbol):
        bt += f" --symbol {symbol}"
    if tf and tf in TIMEFRAMES:
        bt += f" --tf {tf}"
    verify = f"python -m fx strategy verify {code}"
    if isinstance(verify_range, dict):
        # 只用重新格式化的日期。凍結檔中的文字不能直接拼入可複製的命令。
        try:
            start, end = (datetime.fromisoformat(verify_range.get(key)) for key in ("start", "end"))
            if start < end:
                verify += f" --start {start.isoformat()} --end {end.isoformat()}"
        except (TypeError, ValueError):
            pass
    return [
        {"cmd": f"python -m fx strategy lint {code}", "what": "查規則單格式，並靜態查實現"},
        {"cmd": verify, "what": "動態查實現（截斷測試、重跑一致；不看成績）"},
        {"cmd": f"python -m fx strategy sample {code} --n 5", "what": "抽 5 筆成交連同 K 線，供人工抽查"},
        {"cmd": f"python -m fx strategy freeze {code}", "what": "凍結當前版本"},
        {"cmd": f"python -m fx screen {code}", "what": "篩選（耗時長；全部通過前四道才會動用驗證段）"},
        {"cmd": bt, "what": "凍結後在調參段回測"},
    ]


def redact(obj, key: str = ""):
    """設置裡名字像憑據的值一律隱去。"""
    if isinstance(obj, dict):
        return {k: ("（已隱去）" if SECRET_KEY_RE.search(str(k)) and not isinstance(v, (dict, list)) and v not in (None, "", [])
                    else redact(v, str(k))) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v, key) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def screen_rules_view(path=None) -> dict:
    """系統頁「篩選門檻」：顯示目前生效的規則（控制台計劃 P0-5），數值直接取自 config/screen_v2.yaml。"""
    import json as _json
    from ..screen.v2_rules import load_rules
    try:
        snap = load_rules(path)
    except ValueError as exc:
        return {"error": str(exc)}
    cfg = _json.loads(snap._config_json)
    a, b = cfg.get("A") or {}, cfg.get("B") or {}
    conf = cfg.get("confidence_by_symbol_family_n") or []
    a3 = a.get("A3") or {}
    bmin = b.get("minimum_trades_by_interval") or {}
    conf_text = "、".join((f"N {c['n_min']}–{c['n_max']}" if c.get("n_max") is not None else f"N {c['n_min']} 以上")
                         + f"：{c['one_sided_confidence'] * 100:g}%" for c in conf)
    fixed = a.get("A2", {}).get("fixed_spread_pips") or {}

    def cost_label(case):
        if case.get("mode") == "data":
            return f"數據點差＋滑點 {case.get('slippage_pips'):g} 點"
        if case.get("mode") == "fixed":
            return "固定較差點差（" + "／".join(f"{k} {v:g}" for k, v in fixed.items()) + " 點）"
        return str(case.get("name"))
    return {
        "active": snap.enabled, "ruleset_id": snap.ruleset_id, "config_sha256": snap.config_sha256,
        "activated_at_utc": (cfg.get("activation") or {}).get("activated_at_utc"),
        "items": [
            ["A 類首輪筆數至少", str(a.get("minimum_trades"))],
            ["A1 期望值單側下界", f"逐筆重抽與區塊重抽兩者取嚴，須 > 0；信心水準按家族數 N：{conf_text}"],
            ["A2 成本壓力", "三種成本下期望值皆為正：" + "；".join(cost_label(c) for c in a.get("A2", {}).get("cases", []))],
            ["A3 年度與集中度", f"盈利年份 ≥ {a3.get('positive_years_fraction_min', 0) * 100:g}%；去掉最好一年仍為正；"
                                f"去掉最好 {a3.get('after_removing_best_trade_fraction', 0) * 100:g}% 筆仍為正"],
            *([["A 類首輪區間", "只用調參段（含 A4 相關性）"]] if a.get("first_batch_window") == "b_tune" else []),
            *([["A5 驗證段（第二批）", f"A1–A3 都過才跑；每個版本只用一次；筆數 ≥ {(a.get('validation_gate') or {}).get('minimum_trades')}、"
                                       "期望值單側下界 > 0"]] if a.get("validation_gate") else []),
            ["A4 相關性去重", f"同品種同類日收益相關 > {(a.get('A4') or {}).get('threshold')} 視為重複"],
            ["B 類筆數至少", f"調參段 {bmin.get('tune_minimum')} 筆、驗證段 {bmin.get('validate_minimum')} 筆"],
            ["第二輪", "保留段一次；通過後才加入影子"],
            ["上線前影子", "加入後至少 "
                      f"{((cfg.get('second_round') or {}).get('shadow') or {}).get('minimum_calendar_months')} 個月、"
                      f"{((cfg.get('second_round') or {}).get('shadow') or {}).get('minimum_closed_trades')} 筆平倉、"
                      "對帳全過、期望值不低於首輪下界"],
        ],
    }
