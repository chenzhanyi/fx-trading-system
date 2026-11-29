"""「fx-next 原引擎」第二後端轉接層（外部驗證專用）。

直接以同事系統 fx-next 自己的引擎（fx.core.engine.fx_engine.run_rule）跑它的 YAML 規則。
兩邊頂層套件都叫 ``fx``，不能在同一個直譯器裡載入，所以引擎在獨立 venv（Python 3.11，依上游
requirements.lock）的子程序裡跑：本模組只負責

1. 檢查數據用途：只准調參段（沿用 fx.backtest.segments 的分段設定，不另造日期常數）；
2. 從本機 M1（data/m1/<品種>/<年>.parquet）切出窗口（含預熱）寫成 npz 暫存檔；
3. 呼叫工作端 ``fx_next_backend_worker.py``（逾時、非零退出、stderr 都清楚回報）；
4. 把結果轉成本機成交紀錄欄位，並附後端標記與三個指紋（上游代碼、lock、規則 YAML）。

結果**不得**進篩選排名或影子盤：本模組不寫任何策略目錄、不碰 fx.screen／fx.shadow，
只回傳給外部驗證頁獨立顯示。上游原始碼只讀。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

BACKEND = "fx-next-engine"
WORKER = Path(__file__).resolve().with_name("fx_next_backend_worker.py")
#: 上游引擎讀到「結束日翌日」整天（legacy 期末口徑），故切窗口時多帶兩天。
TAIL_DAYS = 2
#: 上游 PRICE_FIELDS（fx_features.py；含 volume），npz 欄位與之一一對應。
PRICE_FIELDS = ("bid_open", "bid_high", "bid_low", "bid_close",
                "ask_open", "ask_high", "ask_low", "ask_close", "volume")
MAX_RULE_BYTES = 256 * 1024
_TREE_SKIP_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache"}


class BackendUnavailable(RuntimeError):
    """第二後端環境未就緒（venv 或上游原始碼不存在）。訊息可直接顯示給使用者。"""


class BackendError(RuntimeError):
    """工作端失敗（逾時、非零退出、輸出無效）。"""


class SegmentRefused(ValueError):
    """請求的區間（含預熱與期末延伸）超出調參段。"""


# ---------------------------------------------------------------- 設定與指紋


def backend_settings(settings: dict | None = None) -> dict:
    from ..data import config

    raw = dict((settings if settings is not None else config.settings()).get("fx_next_backend") or {})
    upstream = Path(os.path.expanduser(str(raw.get("upstream_root") or "/Users/mac/Projects/fx-next-upstream")))
    py = Path(os.path.expanduser(str(raw.get("venv_python") or ".cache/fx-next-backend/venv/bin/python")))
    if not py.is_absolute():
        py = config.ROOT / py
    if not upstream.is_absolute():
        upstream = config.ROOT / upstream
    return {"upstream_root": upstream, "venv_python": py,
            "timeout_s": float(raw.get("timeout_s", 900)),
            "warmup_days": int(raw.get("warmup_days", 200))}


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def lock_sha256(upstream_root: Path) -> str | None:
    lock = Path(upstream_root) / "requirements.lock"
    return _sha_file(lock) if lock.is_file() else None


def upstream_fingerprint(upstream_root: Path) -> dict:
    """上游代碼指紋：有 git 用 HEAD；否則（或另外）為 src 樹逐檔雜湊（相對路徑排序，略過快取）。"""
    root = Path(upstream_root)
    src = root / "src"
    lines = []
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if d not in _TREE_SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")) or name == ".DS_Store":
                continue
            p = Path(dirpath) / name
            lines.append(f"{p.relative_to(src).as_posix()}\t{_sha_file(p)}\n")
    lines.sort()
    out = {"kind": "src-tree", "src_tree_sha256": hashlib.sha256("".join(lines).encode()).hexdigest(),
           "files": len(lines)}
    if (root / ".git").exists():
        try:
            head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                                  text=True, timeout=10)
            if head.returncode == 0:
                out["git_head"] = head.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return out


def availability(settings: dict | None = None) -> dict:
    """環境是否就緒；不就緒時附可操作的提示（頁面直接顯示，不報 500）。"""
    cfg = backend_settings(settings)
    problems = []
    if not (cfg["upstream_root"] / "src" / "fx" / "core" / "engine" / "fx_engine.py").is_file():
        problems.append(f"找不到 fx-next 原始碼：{cfg['upstream_root']}。請在設定檔 fx_next_backend.upstream_root 指向同事系統的原始碼資料夾。")
    if not cfg["venv_python"].is_file():
        problems.append("fx-next 原引擎的獨立 Python 環境尚未建立。請在專案根目錄執行："
                        ".venv/bin/python scripts/setup_fx_next_backend.py")
    return {"ready": not problems, "problems": problems,
            "upstream_root": str(cfg["upstream_root"]), "venv_python": str(cfg["venv_python"])}


# ---------------------------------------------------------------- 區間與數據


def _day(value, field: str) -> pd.Timestamp:
    try:
        t = pd.Timestamp(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 日期格式無效") from None
    if pd.isna(t):
        raise ValueError(f"{field} 日期格式無效")
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    if t != t.normalize():
        raise ValueError(f"{field} 必須是整日（fx-next 引擎以日期為界）")
    return t


@dataclass(frozen=True)
class Window:
    start: pd.Timestamp        # 回測開始日（含）
    end: pd.Timestamp          # 回測結束日（含；上游口徑）
    load_start: pd.Timestamp   # 預熱起點（含）
    read_end: pd.Timestamp     # 實際讀到（不含）


def resolve_window(segments: dict, start, end, warmup_days: int) -> Window:
    """把 [start, end]（上游以結束日「含」計）換成實際讀取範圍，並核對整段落在調參段內。

    上游 legacy 期末口徑會讀到結束日翌日整天（期末仍持倉者以期後首根開市價平倉），
    預熱向前 warmup_days 天但不早於調參段起點（上游 DATA_START 同為 2015-01-01）。
    讀取範圍任何部分超出調參段（觸及驗證段、保留段）一律拒絕。
    """
    from ..backtest.segments import segment_range

    s, e = _day(start, "開始"), _day(end, "結束")
    if s > e:
        raise ValueError("開始日不得晚於結束日")
    t0, t1 = segment_range(segments, "tune")
    if t0 is None or t1 is None:
        raise SegmentRefused("調參段設定不完整，拒絕執行")
    load_start = max(s - pd.Timedelta(days=int(warmup_days)), t0)
    read_end = e + pd.Timedelta(days=TAIL_DAYS)
    if s < t0 or read_end > t1:
        raise SegmentRefused(
            f"fx-next 原引擎只准用調參段數據（{t0.date()} 至 {t1.date()} 前）；"
            f"所請區間連同期末延伸需讀到 {read_end.date()}，已觸及驗證段或保留段，拒絕執行")
    return Window(s, e, load_start, read_end)


def write_minutes_npz(m1: pd.DataFrame, lo: pd.Timestamp, hi: pd.Timestamp, path: Path) -> int:
    """把本機 M1（time + bid/ask OHLC + volume）切出 [lo, hi) 寫成 npz：t_minutes（紀元分鐘）＋9 個價格欄。"""
    if m1.empty:
        return 0
    t = pd.to_datetime(m1["time"], utc=True)
    mask = (t >= lo) & (t < hi)
    part = m1.loc[mask]
    if part.empty:
        return 0
    stamps = pd.to_datetime(part["time"], utc=True).dt.as_unit("ns")
    t_ns = stamps.to_numpy("datetime64[ns]").view("int64")
    if np.any(t_ns % 60_000_000_000):
        raise ValueError("M1 時間戳不是整分鐘")
    order = np.argsort(t_ns, kind="stable")
    arrays = {"t_minutes": (t_ns // 60_000_000_000).astype(np.int64)[order]}
    if np.any(np.diff(arrays["t_minutes"]) <= 0):
        raise ValueError("M1 時間戳有重複")
    for name in PRICE_FIELDS:
        arrays[name] = part[name].to_numpy("float64")[order]
    np.savez(path, **arrays)
    return int(arrays["t_minutes"].size)


def _read_m1(data_dir: Path, symbol: str, lo: pd.Timestamp, hi: pd.Timestamp) -> pd.DataFrame:
    from ..data import store

    years = range(lo.year, (hi - pd.Timedelta(minutes=1)).year + 1)
    return store.read_m1(data_dir, symbol, years=years)


# ---------------------------------------------------------------- 工作端


def _run_worker(cfg: dict, task: dict, workdir: Path, timeout_s: float) -> dict:
    task_path, out_path = workdir / "task.json", workdir / "result.json"
    task = dict(task, out_path=str(out_path))
    task_path.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("FX_", "PYTHON", "VIRTUAL_ENV"))}
    env.update(PYTHONPATH=str(cfg["upstream_root"] / "src"), PYTHONDONTWRITEBYTECODE="1",
               PYTHONNOUSERSITE="1", FX_NEXT_DATA_ROOT=str(workdir / "fx-next-data"))
    (workdir / "fx-next-data").mkdir(exist_ok=True)
    cmd = [str(cfg["venv_python"]), "-B", str(WORKER), str(task_path)]
    try:
        done = subprocess.run(cmd, cwd=str(workdir), env=env, capture_output=True, text=True,
                              timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        tail = (exc.stderr or "")[-1500:] if isinstance(exc.stderr, str) else ""
        raise BackendError(f"fx-next 原引擎逾時（超過 {timeout_s:.0f} 秒）未完成。{tail}") from None
    except OSError as exc:
        raise BackendUnavailable(f"無法啟動 fx-next 原引擎的 Python：{exc}") from None
    result = None
    if out_path.is_file():
        try:
            result = json.loads(out_path.read_text(encoding="utf-8"))
        except ValueError:
            result = None
    if done.returncode != 0:
        detail = (result or {}).get("error") if isinstance(result, dict) else None
        stderr = (done.stderr or "").strip()[-2000:]
        raise BackendError(f"fx-next 原引擎失敗（退出碼 {done.returncode}）："
                           f"{detail or '沒有錯誤摘要'}" + (f"\n--- stderr ---\n{stderr}" if stderr else ""))
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise BackendError("fx-next 原引擎沒有寫出有效結果" + (f"：{(done.stderr or '')[-1500:]}" if done.stderr else ""))
    result["_stderr_tail"] = (done.stderr or "")[-1500:]
    return result


# ---------------------------------------------------------------- 結果轉換


def _f(value):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def to_local_trades(run: dict) -> list[dict]:
    """上游逐筆（Decimal 已轉字串）→ 本機成交紀錄欄位；原字串欄保留在 upstream_row。"""
    out = []
    side_map = {"long": "long", "short": "short", "buy": "long", "sell": "short", "多": "long", "空": "short"}
    for number, t in enumerate(run.get("trades") or [], 1):
        exits = t.get("exits") or []
        last = exits[-1] if exits else {}
        out.append({
            "number": number,
            "backend": BACKEND,
            "version": t.get("version"), "tier": t.get("tier"),
            "symbol": t.get("symbol"),
            "trading_day": t.get("trading_day"),
            "direction": side_map.get(str(t.get("side")).lower(), t.get("side")),
            "entry_time": t.get("entry_time"), "entry_price": _f(t.get("entry_price")),
            "initial_stop": _f(t.get("initial_stop")), "one_r_price": _f(t.get("one_r")),
            "exit_time": last.get("time"), "exit_price": _f(last.get("price")),
            "exit_reason": "/".join(str(x.get("reason") or "") for x in exits),
            "exits": exits,
            "spread_pips": _f(t.get("spread_pips")), "slippage_pips": _f(t.get("slippage_pips")),
            "swap_pips": _f(t.get("swap_pips")), "swap_usd": _f(t.get("swap_usd")),
            "net_r": _f(t.get("r")), "r_multiple": _f(t.get("r")),
            "r_text": t.get("r"),
            "seq": t.get("seq"), "concurrency": t.get("concurrency"),
            "upstream_row": t.get("row"),
        })
    return out


# ---------------------------------------------------------------- 入口


def run_rule_yaml(rule_text: str, *, symbol: str, start, end, tier: str = "normal", version: str = "all",
                  end_policy: str = "legacy", data_dir: Path | None = None, segments: dict | None = None,
                  settings: dict | None = None, write_dir: Path | None = None,
                  timeout_s: float | None = None) -> dict:
    """以 fx-next 原引擎跑一份 YAML 規則；回傳含後端標記、指紋與逐筆結果的字典。

    data_dir：本機數據根（預設 settings 的 data_dir；只讀 data/m1）。segments：預設 settings 的分段。
    write_dir：另把上游格式的 trades.csv 等寫到此資料夾（黃金對照用；None＝不寫）。
    """
    from ..data import config

    if not isinstance(rule_text, str) or not rule_text.strip():
        raise ValueError("請提供 fx-next 規則 YAML")
    raw = rule_text.encode("utf-8")
    if len(raw) > MAX_RULE_BYTES:
        raise ValueError("規則 YAML 超過 256 KB")
    if any(ord(c) < 32 and c not in "\t\n\r" for c in rule_text):
        raise ValueError("規則 YAML 含控制字元")
    if end_policy not in ("legacy", "strict"):
        raise ValueError("期末口徑只能是 legacy 或 strict")
    if not isinstance(symbol, str) or not symbol.isalnum() or not symbol.isupper() or len(symbol) > 12:
        raise ValueError("品種代碼無效")
    all_settings = settings if settings is not None else config.settings()
    cfg = backend_settings(all_settings)
    segs = segments if segments is not None else all_settings["segments"]
    window = resolve_window(segs, start, end, cfg["warmup_days"])   # 先查用途，再看環境與數據
    state = availability(all_settings)
    if not state["ready"]:
        raise BackendUnavailable("；".join(state["problems"]))
    data_root = Path(data_dir) if data_dir is not None else config.data_dir()
    started = time.monotonic()
    m1 = _read_m1(data_root, symbol, window.load_start, window.read_end)
    with tempfile.TemporaryDirectory(prefix="fx-next-backend-") as temp:
        work = Path(temp)
        rule_path = work / "rule.yaml"
        rule_path.write_bytes(raw)
        npz = work / "m1.npz"
        rows = write_minutes_npz(m1, window.load_start, window.read_end, npz)
        if rows == 0:
            raise ValueError(f"{symbol} 在 {window.load_start.date()} 至 {window.read_end.date()} 沒有 M1 數據")
        task = {"rule_path": str(rule_path), "version": version, "symbol": symbol, "tier": tier,
                "start": window.start.date().isoformat(), "end": window.end.date().isoformat(),
                "load_start": window.load_start.date().isoformat(), "m1_path": str(npz),
                "end_policy": end_policy, "write_dir": str(write_dir) if write_dir else None}
        limit = float(timeout_s if timeout_s is not None else cfg["timeout_s"])
        try:
            result = _run_worker(cfg, task, work, limit)
        except BackendError as exc:
            if "NEEDS_ANCHOR" not in str(exc):
                raise
            # 規則引用組件：上游要求組件行情由錨點日（2015-01-01）起計；另寫一份由調參段起點開始的窗口。
            from ..backtest.segments import segment_range
            t0 = segment_range(segs, "tune")[0]
            anchor = work / "anchor.npz"
            full = _read_m1(data_root, symbol, t0, window.read_end)
            write_minutes_npz(full, t0, window.read_end, anchor)
            result = _run_worker(cfg, dict(task, anchor_m1_path=str(anchor)), work, limit)
    del m1
    runs = result.get("runs") or []
    trades = []
    for run in runs:
        local = to_local_trades(run)
        run["trade_count"] = len(local)
        trades.extend(local)
    for n, row in enumerate(trades, 1):
        row["number"] = n
    return {
        "backend": BACKEND,
        "symbol": symbol, "tier": tier, "version": version, "end_policy": end_policy,
        "start": window.start.date().isoformat(), "end": window.end.date().isoformat(),
        "load_start": window.load_start.date().isoformat(), "read_end": window.read_end.date().isoformat(),
        "minutes_sent": rows,
        "rule_sha256": hashlib.sha256(raw).hexdigest(),
        "upstream_sha256": result.get("rules_sha256"),
        "family": result.get("family"), "versions": result.get("versions"),
        "upstream_fingerprint": upstream_fingerprint(cfg["upstream_root"]),
        "lock_sha256": lock_sha256(cfg["upstream_root"]),
        "worker_python": result.get("python"), "worker_packages": result.get("packages"),
        "engine_code_sha256": result.get("engine_code_sha256"),
        "runs": runs, "trades": trades, "trade_count": len(trades),
        "elapsed_s": round(time.monotonic() - started, 3),
        "stderr_tail": result.get("_stderr_tail", ""),
    }
