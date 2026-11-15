"""python -m fx screen：五道門加相關性。篩選而非排名——每條標準是一道過/不過的門。

門 1 筆數：調參段全段、預設參數、數據點差，成交筆數 ≥ min_trades_tune。
門 2 基準為正：同一次回測，每筆期望（點）> 0。
門 3 成本壓力：調參段按 cost_stress 每一檔重跑，每檔每筆期望 > 0。
門 4 參數鄰域：每個非「固定」參數單獨上下各挪一步重跑調參段；每筆期望 > 0 的鄰居比例 ≥ 門檻，
     且沒有任何鄰居低於 −基準期望。
門 5 驗證段：前四道全過才跑；筆數 ≥ 按天數折算的門檻，每筆期望 > 0。每次動用追加一行 validation_usage.log。
前一道不過就停，後面標「未查」。保留段：區間在組裝時就檢查，引擎另有守衛（從不傳 HoldoutPass）。

「每筆期望（點）」：每筆成交的點數按手數加權（一筆的美元盈虧 ÷ 每點價值 ÷ screen.lots，
等於點數 × 實際開倉手數 ÷ screen.lots），再對筆數取平均。size_factor 縮小的倉位按比例少算；
分批平倉的筆按整筆算（各次平倉的美元合計）。另記不加權的平均點數供參考。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .runs import RunSpec, run_many

RECORD_NAME = "篩選記錄.json"
SUMMARY_NAME = "_篩選總表.json"
GATE_NAMES = {1: "筆數", 2: "基準為正", 3: "成本壓力", 4: "參數鄰域", 5: "驗證段"}
SCREEN_FILES = ["src/fx/screen/core.py", "src/fx/screen/runs.py", "src/fx/screen/corr.py",
                "src/fx/screen/remote.py", "src/fx/screen/remote_worker.py", "src/fx/backtest/disk_market.py",
                "src/fx/web/market_cache.py", "src/fx/data/cache_files.py"]


class ScreenRefused(Exception):
    pass


def _utc(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def system_sha256() -> dict:
    """系統代碼指紋：策略依賴的系統代碼（與凍結時記的同一份）加上篩選代碼本身。"""
    from ..data.config import ROOT
    from ..stratgen.freeze import deps_sha256
    from ..stratgen.sheet import file_sha256
    deps = deps_sha256()
    files = {**deps["files"], **{f: file_sha256(ROOT / f) for f in SCREEN_FILES if (ROOT / f).is_file()}}
    combined = hashlib.sha256("".join(f"{k}={v}\n" for k, v in sorted(files.items())).encode()).hexdigest()
    return {"files": files, "combined": combined, "deps_combined": deps["combined"]}


# ── 讀策略 ──────────────────────────────────────────────
@dataclass
class Param:
    name: str
    default: float | int
    lo: float | int
    hi: float | int
    is_int: bool
    fixed: bool


@dataclass
class Target:
    code: str
    dir: Path
    name: str
    version: int
    symbol: str
    timeframe: str
    sheet_sha256: str
    code_sha256: str
    params: list[Param]
    defaults: dict


def load_target(code_dir: Path, symbols: dict | None = None, *, expected_version: int | None = None,
                expected_fingerprint: tuple[str, str] | None = None) -> Target:
    """只接受已凍結、與凍結版本一致、凍結後系統代碼沒改過（或已經 verify 確認）的策略。"""
    from ..data import config
    from ..stratgen.freeze import freeze_status
    from ..stratgen.sheet import SHEET_NAME, param_default, param_range, parse
    from ..strategies.loader import CODE_RE, StrategyLoadError, load_module

    code_dir = Path(code_dir)
    code = code_dir.name
    if not CODE_RE.fullmatch(code):
        raise ScreenRefused(f"{code}：代號不合法")
    if not (code_dir / SHEET_NAME).is_file():
        raise ScreenRefused(f"{code}：沒有規則單")
    if not (code_dir / "strategy.py").is_file():
        raise ScreenRefused(f"{code}：還沒有 strategy.py")
    st = freeze_status(code_dir)
    if st["status"] == "unfrozen":
        raise ScreenRefused(f"{code}：未凍結。只篩選已凍結的策略；先走完 lint、verify、freeze")
    if st["status"] == "mismatch":
        raise ScreenRefused(f"{code}：規則單或 strategy.py 與凍結版本 v{st['version']} 不一致；改動須升版本重新凍結")
    if st.get("deps_changed"):
        raise ScreenRefused(f"{code}：凍結後系統代碼改過（{'、'.join(st['deps_changed'])}），成交還沒經過確認；"
                            f"先運行 python -m fx strategy verify {code}")
    if expected_version is not None and st["version"] != expected_version:
        raise ScreenRefused(f"{code}：凍結版本已改變，請刷新後重試")
    if expected_fingerprint is not None and (st["sheet_sha256"], st["code_sha256"]) != expected_fingerprint:
        raise ScreenRefused(f"{code}：策略指紋已改變，請刷新後重新提交")
    sh = parse(code_dir / SHEET_NAME)
    symbol, tf = sh.info_value("品種"), sh.info_value("判定週期")
    syms = config.symbols() if symbols is None else symbols
    if symbol not in syms:
        raise ScreenRefused(f"{code}：規則單的品種 {symbol!r} 不在 config/symbols.yaml 裡")
    if not tf:
        raise ScreenRefused(f"{code}：規則單沒有判定週期")
    try:
        mod = load_module(code_dir)
    except StrategyLoadError as e:
        raise ScreenRefused(str(e)) from None
    defaults = dict(mod.DEFAULTS)
    params = []
    for p in sh.params:
        d, r = param_default(p), param_range(p)
        if d is None or r is None:
            raise ScreenRefused(f"{code}：參數表 {p.name} 的預設值或允許範圍讀不出來")
        if p.name not in defaults or defaults[p.name] != d or isinstance(defaults[p.name], bool) != isinstance(d, bool):
            raise ScreenRefused(f"{code}：參數表 {p.name} 與 strategy.py 的 DEFAULTS 不一致")
        lo, hi = r
        is_int = all(isinstance(x, int) and not isinstance(x, bool) for x in (d, lo, hi))
        params.append(Param(p.name, d, lo, hi, is_int, p.range_raw.strip() == "固定" or lo == hi))
    return Target(code, code_dir, sh.info_value("名稱") or code, int(st["version"]), symbol, tf,
                  st["sheet_sha256"], st["code_sha256"], params, defaults)


def neighbors(params: list[Param], frac: float) -> tuple[list[dict], list[dict]]:
    """返回 (鄰居, 跳過的)。開關切換取值，整數 ±1、小數 ± 範圍寬度 × frac；越界夾到邊界。"""
    out, skipped = [], []
    for p in params:
        if p.fixed:
            continue
        if isinstance(p.default, bool):
            out.append({"param": p.name, "side": "下" if p.default else "上", "value": not p.default,
                        "default": p.default, "clamped": False})
            continue
        step = 1 if p.is_int else (p.hi - p.lo) * frac
        seen = set()
        for side, raw in (("下", p.default - step), ("上", p.default + step)):
            v = min(max(raw, p.lo), p.hi)
            v = int(v) if p.is_int else round(float(v), 10)
            clamped = v != (int(raw) if p.is_int else round(float(raw), 10))
            if v == p.default:
                skipped.append({"param": p.name, "side": side, "value": v, "why": "夾到邊界後與預設相同"})
                continue
            if v in seen:
                skipped.append({"param": p.name, "side": side, "value": v, "why": "與另一側相同"})
                continue
            seen.add(v)
            out.append({"param": p.name, "side": side, "value": v, "default": p.default, "clamped": clamped})
    return out, skipped


# ── 成績 ────────────────────────────────────────────────
def metrics(result: dict, spec: dict, lots: float) -> dict:
    """按手數加權的點數。spec 是品種規格。"""
    per_pip = float(spec["pip_size"]) * float(spec["contract_size"]) * lots
    tr = result["trades"]
    n = len(tr)
    w = [t["pnl_usd"] / per_pip for t in tr]
    out = {"n_trades": n, "n_rejects": result.get("n_rejects", 0)}
    if n:
        out.update({"expectancy_pips": sum(w) / n, "total_pips": sum(w),
                    "expectancy_pips_unweighted": sum(t["pnl_pips"] for t in tr) / n,
                    "win_rate": sum(1 for x in w if x > 0) / n,
                    "n_scaled": sum(1 for t in tr if t["size_factor"] != 1.0),
                    "n_partial": sum(1 for t in tr if t["n_partials"])})
    else:
        out.update({"expectancy_pips": None, "total_pips": 0.0, "expectancy_pips_unweighted": None,
                    "win_rate": None, "n_scaled": 0, "n_partial": 0})
    return out


def daily_pips(result: dict, spec: dict, lots: float) -> pd.Series:
    """每日盈虧（點，按手數加權），按出場時刻的 UTC 日期歸日；分批平倉整筆算在最後出場那天。"""
    per_pip = float(spec["pip_size"]) * float(spec["contract_size"]) * lots
    if not result["trades"]:
        return pd.Series(dtype=float)
    days = [_utc(t["exit_time"]).normalize() for t in result["trades"]]
    return pd.Series([t["pnl_usd"] / per_pip for t in result["trades"]], index=days).groupby(level=0).sum()


def _pos(x) -> bool:
    return x is not None and x > 0


# ── 使用記錄 ────────────────────────────────────────────
def validation_log_path(override=None) -> Path:
    if override is not None:
        return Path(override)
    from ..data import config
    return config.path("validation_log")


def _validation_lock_dir(path: Path) -> Path:
    from ..data import config

    key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
    return config.ROOT / ".cache" / "screen" / "locks" / f"validation-{key}"


@contextmanager
def _file_lock(path: Path, *, shared: bool = False):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def _log_uses(path: Path, t: Target) -> int:
    with _file_lock(_validation_lock_dir(path) / "ledger.lock", shared=True):
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    n = 0
    for line in lines:
        f = line.split("\t")
        if len(f) >= 5 and f[1] == t.code and f[3] == t.sheet_sha256 and f[4] == t.code_sha256:
            n += 1
    return n


def _append_log(path: Path, t: Target, rng, passed: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(_validation_lock_dir(path) / "ledger.lock"), path.open("a", encoding="utf-8") as f:
        if f.tell() == 0:
            f.write("# 驗證段使用記錄（自動追加，入庫）：UTC 時間\t策略\t版本\t規則單指紋\tstrategy.py 指紋\t"
                    "品種\t判定週期\t起\t止\t結果\n")
        f.write("\t".join([_now(), t.code, f"v{t.version}", t.sheet_sha256, t.code_sha256, t.symbol, t.timeframe,
                           str(rng[0]), str(rng[1]), "通過" if passed else "不通過"]) + "\n")
        f.flush()
        os.fsync(f.fileno())


def validation_pending_path(path: Path, code: str, sheet_sha256: str, code_sha256: str) -> Path:
    path = path.resolve()
    key = hashlib.sha256(f"{code}\t{sheet_sha256}\t{code_sha256}".encode()).hexdigest()
    return path.parent / f".{path.name}.pending" / key


def _fsync_dirs(*directories: Path) -> None:
    for directory in directories:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _mark_validation_pending(path: Path, t: Target) -> bool:
    """Reserve a remote use before sending it, including when the controller is killed.

    Returns True only when this call created the marker (it did not exist before), so a
    marker left by an earlier, unconfirmed attempt is never removed on this run's behalf.
    """
    marker = validation_pending_path(path, t.code, t.sheet_sha256, t.code_sha256)
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        created = True
    except FileExistsError:
        created = False
    _fsync_dirs(marker.parent, marker.parent.parent)
    return created


def _release_unstarted_markers(path: Path, to_run: list, created: set, exc: BaseException, progress) -> None:
    """Remove one gate-5 marker, only with positive proof its remote computation never started.

    Proof is the identity ``fx.screen.remote`` attaches to an exception raised in a
    controller-side phase strictly before the remote launch command. Only the marker of that
    one target is removed, and only if this run created it; every other target keeps its
    marker (no reliance on dispatch order). No identity, an unknown target or a duplicated
    identity keeps every marker.
    """
    from .remote import not_started_identity

    identity = not_started_identity(exc)
    keys = [(t.code, t.sheet_sha256, t.code_sha256) for t in to_run]
    if identity is None or keys.count(identity) != 1:
        return
    t = to_run[keys.index(identity)]
    if t.code not in created:
        return
    marker = validation_pending_path(path, *identity)
    try:
        marker.unlink()
        _fsync_dirs(marker.parent)
    except OSError:
        return
    progress(f"    {t.code}：驗證段計算在送往工作站之前已失敗，確認未開始，已移除這次建立的驗證段保護記錄")


def read_record(code_dir: Path) -> dict | None:
    p = Path(code_dir) / RECORD_NAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return None


# ── 主流程 ──────────────────────────────────────────────
def screen_config(cfg: dict | None = None) -> dict:
    if cfg is not None:
        return cfg
    from ..data import config
    return config.settings()["screen"]


def segment_ranges(segments: dict) -> dict:
    """調參段、驗證段的區間；任何一段觸及保留段或沒有終點 ⟹ 拒絕（篩選絕不碰保留段）。"""
    from ..backtest.segments import overlaps_holdout, segment_range
    out = {}
    for name in ("tune", "validate"):
        a, b = segment_range(segments, name)
        if b is None or not a < b:
            raise ScreenRefused(f"分段 {name} 的區間不完整")
        if overlaps_holdout(segments, a, b):
            raise ScreenRefused(f"分段 {name}（{a.date()} ~ {b.date()}）觸及保留段；篩選不碰保留段，請檢查 settings.yaml")
        out[name] = (a, b)
    return out


@dataclass
class Ctx:
    cfg: dict
    segments: dict
    ranges: dict
    symbols: dict
    data_dir: Path
    cache_dir: Path | None
    workers: int
    warmup_days: int
    initial_balance: float
    system: dict
    progress: object


def _spec(ctx: Ctx, t: Target, seg: str, params: dict, mode: str, spread, slip, label: str,
          cacheable=True) -> RunSpec:
    a, b = ctx.ranges[seg]
    return RunSpec(code=t.code, code_dir=str(t.dir), sheet_sha256=t.sheet_sha256, code_sha256=t.code_sha256,
                   deps_combined=ctx.system["deps_combined"], symbol=t.symbol, spec=dict(ctx.symbols[t.symbol]),
                   timeframe=t.timeframe, start=a.isoformat(), end=b.isoformat(), params=dict(params),
                   cost_mode=mode, spread_pips=None if spread is None else float(spread),
                   slippage_pips=float(slip), lots=float(ctx.cfg["lots"]), warmup_days=int(ctx.warmup_days),
                   data_dir=str(ctx.data_dir), segments=ctx.segments, initial_balance=float(ctx.initial_balance),
                   cacheable=cacheable, label=f"{t.code} {label}", system_combined=ctx.system["combined"])


def _tiers(ctx: Ctx, t: Target) -> list[dict]:
    out = []
    for tier in ctx.cfg["cost_stress"]:
        mode = tier.get("mode", "data")
        spread = None
        if mode == "fixed":
            spread = (ctx.cfg.get("fixed_spread_pips") or {}).get(t.symbol)
            if spread is None:
                raise ScreenRefused(f"screen.fixed_spread_pips 沒有 {t.symbol} 的點差")
        out.append({"name": tier["name"], "mode": mode, "spread_pips": spread,
                     "slippage_pips": float(tier.get("slippage_pips", 0.0))})
    return out


def _unchecked(gid: int) -> dict:
    return {"id": gid, "name": GATE_NAMES[gid], "status": "unchecked"}


def screen_targets(targets: list[Target], ctx: Ctx, *, rerun: bool = False, validation_log=None,
                   tune_only: bool = False) -> dict:
    """對多個策略分階段過門（每一階段把所有策略的回測放進同一個進程池）。返回 {代號: (記錄, 基準結果)}。"""
    cfg, P = ctx.cfg, ctx.progress
    t0 = {t.code: time.perf_counter() for t in targets}
    gates = {t.code: {} for t in targets}
    secs = {t.code: 0.0 for t in targets}           # 這個策略自己的回測計算秒數（命中緩存的不算）
    base_res = {}

    def tally(code, r):
        if not r.get("cached"):
            secs[code] += float(r.get("seconds") or 0.0)
    alive = list(targets)

    # 門 1、門 2：基準
    P(f"門 1–2：調參段基準回測（{len(alive)} 個策略）")
    res = run_many([_spec(ctx, t, "tune", t.defaults, "data", None, 0.0, "調參段基準") for t in alive],
                   workers=ctx.workers, cache_dir=ctx.cache_dir, progress=P)
    nxt = []
    for t, r in zip(alive, res):
        tally(t.code, r)
        m = metrics(r, ctx.symbols[t.symbol], cfg["lots"])
        base_res[t.code] = r
        thr = int(cfg["min_trades_tune"])
        g1 = {"id": 1, "name": GATE_NAMES[1], "status": "pass" if m["n_trades"] >= thr else "fail",
              "n_trades": m["n_trades"], "threshold": thr, "metrics": m, "cached": r["cached"]}
        gates[t.code][1] = g1
        if g1["status"] == "fail":
            continue
        g2 = {"id": 2, "name": GATE_NAMES[2], "status": "pass" if _pos(m["expectancy_pips"]) else "fail",
              "expectancy_pips": m["expectancy_pips"], "threshold": 0.0, "metrics": m}
        gates[t.code][2] = g2
        if g2["status"] == "pass":
            nxt.append(t)
    alive = nxt

    # 門 3：成本壓力
    if alive:
        P(f"門 3：成本壓力（{len(alive)} 個策略）")
        jobs = [(t, tier) for t in alive for tier in _tiers(ctx, t)]
        res = run_many([_spec(ctx, t, "tune", t.defaults, tier["mode"], tier["spread_pips"], tier["slippage_pips"],
                              "成本檔 " + tier["name"]) for t, tier in jobs],
                       workers=ctx.workers, cache_dir=ctx.cache_dir, progress=P)
        rows = {t.code: [] for t in alive}
        for (t, tier), r in zip(jobs, res):
            tally(t.code, r)
            m = metrics(r, ctx.symbols[t.symbol], cfg["lots"])
            rows[t.code].append({**tier, "metrics": m, "passed": _pos(m["expectancy_pips"])})
        nxt = []
        for t in alive:
            ok = all(x["passed"] for x in rows[t.code])
            gates[t.code][3] = {"id": 3, "name": GATE_NAMES[3], "status": "pass" if ok else "fail",
                                "threshold": 0.0, "tiers": rows[t.code]}
            if ok:
                nxt.append(t)
        alive = nxt

    # 門 4：參數鄰域
    if alive:
        P(f"門 4：參數鄰域（{len(alive)} 個策略）")
        jobs, skipped = [], {}
        for t in alive:
            nb, sk = neighbors(t.params, float(cfg["neighbor_float_frac"]))
            skipped[t.code] = sk
            jobs += [(t, n) for n in nb]
        res = run_many([_spec(ctx, t, "tune", {**t.defaults, n["param"]: n["value"]}, "data", None, 0.0,
                              f"鄰域 {n['param']}={n['value']}") for t, n in jobs],
                       workers=ctx.workers, cache_dir=ctx.cache_dir, progress=P)
        rows = {t.code: [] for t in alive}
        for (t, n), r in zip(jobs, res):
            tally(t.code, r)
            m = metrics(r, ctx.symbols[t.symbol], cfg["lots"])
            rows[t.code].append({**n, "metrics": m, "positive": _pos(m["expectancy_pips"])})
        nxt = []
        for t in alive:
            base = gates[t.code][2]["expectancy_pips"]
            nb = rows[t.code]
            thr = float(cfg["neighbor_min_positive_ratio"])
            floor = -base
            for x in nb:
                e = x["metrics"]["expectancy_pips"]
                x["below_floor"] = e is not None and e < floor
            g = {"id": 4, "name": GATE_NAMES[4], "threshold_ratio": thr, "floor_pips": floor,
                 "neighbors": nb, "skipped": skipped[t.code], "n_neighbors": len(nb)}
            if not nb:
                g.update({"status": "pass", "ratio": None,
                          "note": "沒有可挪動的參數（參數表全是「固定」，或挪一步都夾回預設），本門不適用，按通過處理"})
            else:
                ratio = sum(1 for x in nb if x["positive"]) / len(nb)
                worst = [x for x in nb if x["below_floor"]]
                g.update({"ratio": ratio, "n_positive": sum(1 for x in nb if x["positive"]),
                          "n_below_floor": len(worst),
                          "status": "pass" if ratio >= thr and not worst else "fail"})
            gates[t.code][4] = g
            if g["status"] == "pass":
                nxt.append(t)
        alive = nxt

    # 門 5：驗證段
    if alive and not tune_only:
        log = validation_log_path(validation_log)
        P(f"門 5：驗證段（{len(alive)} 個策略）")
        a, b = ctx.ranges["validate"]
        ta, tb = ctx.ranges["tune"]
        thr = math.ceil(int(cfg["min_trades_tune"]) * (b - a) / (tb - ta) - 1e-9)
        to_run = []
        for t in alive:
            old = read_record(t.dir)
            og = ((old or {}).get("gates") or {}).get("5") if old else None
            same = (old and old.get("version") == t.version and old.get("sheet_sha256") == t.sheet_sha256
                    and old.get("code_sha256") == t.code_sha256)
            if not rerun and same and og and og.get("status") in ("pass", "fail") and og.get("ran_at"):
                gates[t.code][5] = {**og, "reused": True}
                P(f"    {t.code}：同一凍結版本已動用過驗證段（{og['ran_at']}），沿用當時的結果，不重跑、不再記")
                continue
            uses = _log_uses(log, t)
            if uses and not rerun:
                raise ScreenRefused(f"{t.code}：驗證段使用記錄裡已有這個版本的 {uses} 次使用，但篩選記錄裡沒有對應結果；"
                                    "為免重複動用驗證段，要再用一次請加 --rerun")
            if not rerun and validation_pending_path(log, t.code, t.sheet_sha256, t.code_sha256).is_file():
                raise ScreenRefused(f"{t.code}：上一次工作站驗證已開始，結果未確認；請先確認工作站狀態，"
                                    "確定要再動用驗證段才使用 --rerun")
            to_run.append(t)
        remote_run = os.environ.get("FX_SCREEN_WORKER", "local") != "local"
        created = set()
        if remote_run:
            # Created before anything is sent, so a killed controller still leaves it behind.
            for t in to_run:
                if _mark_validation_pending(log, t):
                    created.add(t.code)
        try:
            res = run_many([_spec(ctx, t, "validate", t.defaults, "data", None, 0.0, "驗證段", cacheable=False)
                            for t in to_run], workers=ctx.workers, cache_dir=None, progress=P)
        except BaseException as exc:
            if remote_run and created:
                _release_unstarted_markers(log, to_run, created, exc, P)
            raise
        for t, r in zip(to_run, res):
            tally(t.code, r)
            m = metrics(r, ctx.symbols[t.symbol], cfg["lots"])
            ok = m["n_trades"] >= thr and _pos(m["expectancy_pips"])
            _append_log(log, t, (a.isoformat(), b.isoformat()), ok)
            gates[t.code][5] = {"id": 5, "name": GATE_NAMES[5], "status": "pass" if ok else "fail",
                                "n_trades": m["n_trades"], "threshold_trades": thr,
                                "expectancy_pips": m["expectancy_pips"], "threshold": 0.0, "metrics": m,
                                "ran_at": _now(), "prior_uses": _log_uses(log, t) - 1,
                                "range": [a.isoformat(), b.isoformat()], "reused": False,
                                "system_sha256": ctx.system["combined"]}

    out = {}
    for t in targets:
        g = gates[t.code]
        for gid in GATE_NAMES:
            g.setdefault(gid, _unchecked(gid))
        failed = [gid for gid in GATE_NAMES if g[gid]["status"] == "fail"]
        rec = {"code": t.code, "name": t.name, "version": t.version, "sheet_sha256": t.sheet_sha256,
               "code_sha256": t.code_sha256, "symbol": t.symbol, "timeframe": t.timeframe,
               "screened_at": _now(), "elapsed_seconds": round(time.perf_counter() - t0[t.code], 1),
               "run_seconds": round(secs[t.code], 1),
               "passed": not failed, "stopped_at": failed[0] if failed else None,
               "ranges": {k: [a.isoformat(), b.isoformat()] for k, (a, b) in ctx.ranges.items()},
               "weighting": "每筆點數 × 實際開倉手數 ÷ 固定手數（size_factor 縮小的倉位按比例少算；分批平倉按整筆算）",
               "config": cfg, "system_sha256": ctx.system,
               "gates": {str(k): v for k, v in sorted(g.items())}}
        if tune_only:
            rec["tune_only"] = True
            rec["ranges"].pop("validate", None)
        out[t.code] = (rec, base_res.get(t.code))
    return out


def write_record(code_dir: Path, rec: dict) -> Path:
    from ..backtest.ledger import _jsonable
    p = Path(code_dir) / RECORD_NAME
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(_jsonable(rec), ensure_ascii=False, indent=1) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return p


def make_ctx(*, cfg=None, segments=None, symbols=None, data_dir=None, cache_dir=None, workers=None,
             progress=print) -> Ctx:
    from ..data import config
    st = config.settings()
    cfg = screen_config(cfg)
    segments = st["segments"] if segments is None else segments
    if cache_dir is None:
        cache_dir = Path(cfg.get("cache_dir") or ".cache/screen")
        cache_dir = cache_dir if cache_dir.is_absolute() else config.ROOT / cache_dir
    return Ctx(cfg=cfg, segments=segments, ranges=segment_ranges(segments),
               symbols=config.symbols() if symbols is None else symbols,
               data_dir=Path(data_dir) if data_dir is not None else config.data_dir(),
               cache_dir=Path(cache_dir), workers=int(workers if workers is not None else cfg.get("workers", 6)),
               warmup_days=int(st["backtest"]["warmup_days"]),
               initial_balance=float(st["backtest"]["initial_balance"]), system=system_sha256(),
               progress=progress)


def _screen_locked(code_dirs: list[Path], *, ctx: Ctx, rerun=False, validation_log=None, summary_path=None,
                   tune_only: bool = False, expected_version: int | None = None,
                   expected_fingerprint: tuple[str, str] | None = None) -> dict:
    """篩選一批策略並寫各自的篩選記錄；給 summary_path 時另做相關性並寫總表。

    返回 {"records": {代號: 記錄}, "refused": {代號: 原因}, "summary": 總表或 None}。
    """
    from .corr import correlation_summary
    targets, refused = [], {}
    for d in code_dirs:
        try:
            if expected_fingerprint is not None and (d.is_symlink() or any(
                    (d / name).is_symlink() for name in ("規則單.md", "strategy.py", "凍結.json", RECORD_NAME))):
                raise ScreenRefused(f"{d.name}：策略篩選文件不能是符號鏈結")
            target = load_target(d, ctx.symbols, expected_version=expected_version,
                                 expected_fingerprint=expected_fingerprint)
            if expected_version is not None:
                current = read_record(target.dir)
                same = (current and current.get("version") == target.version
                        and current.get("sheet_sha256") == target.sheet_sha256
                        and current.get("code_sha256") == target.code_sha256)
                if same:
                    return {"records": {target.code: current}, "refused": {}, "summary": None}
            targets.append(target)
        except ScreenRefused as e:
            refused[Path(d).name] = str(e)
    snap = {t.code: dict(t.defaults) for t in targets}
    out = screen_targets(targets, ctx, rerun=rerun, validation_log=validation_log,
                         tune_only=tune_only) if targets else {}
    # 凍結的預設參數不許因篩選而改：模塊裡的 DEFAULTS 與兩個文件指紋都要和開始時一樣
    for t in targets:
        t2 = load_target(t.dir, ctx.symbols)
        if t2.defaults != snap[t.code] or t2.sheet_sha256 != t.sheet_sha256 or t2.code_sha256 != t.code_sha256:
            raise RuntimeError(f"{t.code}：篩選途中預設參數或策略文件被改動，篩選記錄未寫入")
    records = {}
    for code, (rec, _) in out.items():
        records[code] = rec
        if not tune_only:
            t = next(t for t in targets if t.code == code)
            write_record(t.dir, rec)
            if rec["gates"]["5"]["status"] in ("pass", "fail"):
                log = validation_log_path(validation_log)
                validation_pending_path(log, t.code, t.sheet_sha256, t.code_sha256).unlink(missing_ok=True)
    summary = None
    if summary_path is not None and not tune_only:
        summary = correlation_summary(targets, out, refused, ctx)
        from ..backtest.ledger import _jsonable
        Path(summary_path).write_text(json.dumps(_jsonable(summary), ensure_ascii=False, indent=1) + "\n",
                                      encoding="utf-8")
        for code, rec in records.items():                 # 相關性結論也寫回各自的記錄
            rec["correlation"] = summary["strategies"][code].get("correlation")
            write_record(next(t.dir for t in targets if t.code == code), rec)
    return {"records": records, "refused": refused, "summary": summary}


def screen(code_dirs: list[Path], *, ctx: Ctx, rerun=False, validation_log=None, summary_path=None,
           tune_only: bool = False, expected_version: int | None = None,
           expected_fingerprint: tuple[str, str] | None = None) -> dict:
    """Run and persist screening under cross-process locks per strategy.

    Lock codes in a consistent order for overlapping multi-strategy CLI runs.
    Separate short ledger locks let distinct strategies run independently.
    Tune-only runs never inspect or lock the validation ledger.
    """
    if tune_only:
        return _screen_locked(code_dirs, ctx=ctx, rerun=rerun, validation_log=validation_log,
                              summary_path=summary_path, tune_only=True, expected_version=expected_version,
                              expected_fingerprint=expected_fingerprint)
    log_path = validation_log_path(validation_log).resolve()
    lock_dir = _validation_lock_dir(log_path)
    codes = sorted({Path(d).name for d in code_dirs})
    with ExitStack() as locks:
        # Older controllers still take this lock exclusively for the whole run.
        locks.enter_context(_file_lock(lock_dir.with_suffix(".lock"), shared=True))
        for code in codes:
            key = hashlib.sha256(code.encode()).hexdigest()
            locks.enter_context(_file_lock(lock_dir / f"strategy-{key}.lock"))
        if summary_path is not None:
            key = hashlib.sha256(str(Path(summary_path).resolve()).encode()).hexdigest()
            locks.enter_context(_file_lock(lock_dir / f"summary-{key}.lock"))
        return _screen_locked(code_dirs, ctx=ctx, rerun=rerun, validation_log=log_path,
                              summary_path=summary_path, tune_only=False,
                              expected_version=expected_version, expected_fingerprint=expected_fingerprint)


# ── 輸出 ────────────────────────────────────────────────
STATUS_TEXT = {"pass": "通過", "fail": "不通過", "unchecked": "未查"}


def _f(x, d=2):
    return "—" if x is None else f"{x:+.{d}f}"


def render(rec: dict) -> str:
    g = rec["gates"]
    passed_label = "調參段四道門通過" if rec.get("tune_only") else "五道門全部通過"
    lines = [f"{rec['code']}（{rec['name']}，v{rec['version']}，{rec['symbol']} {rec['timeframe']}）："
             + (passed_label if rec["passed"] else f"停在門 {rec['stopped_at']}「{GATE_NAMES[rec['stopped_at']]}」")]
    g1 = g["1"]
    lines.append(f"  門 1 筆數：{STATUS_TEXT[g1['status']]}——調參段 {g1.get('n_trades')} 筆，門檻 ≥ {g1.get('threshold')}")
    g2 = g["2"]
    if g2["status"] != "unchecked":
        m = g2["metrics"]
        lines.append(f"  門 2 基準為正：{STATUS_TEXT[g2['status']]}——每筆期望 {_f(g2['expectancy_pips'])} 點"
                     f"（不加權 {_f(m['expectancy_pips_unweighted'])} 點，勝率 {m['win_rate']:.1%}），門檻 > 0")
    else:
        lines.append("  門 2 基準為正：未查")
    g3 = g["3"]
    if g3["status"] != "unchecked":
        lines.append(f"  門 3 成本壓力：{STATUS_TEXT[g3['status']]}")
        for x in g3["tiers"]:
            lines.append(f"    {x['name']}：每筆期望 {_f(x['metrics']['expectancy_pips'])} 點（{x['metrics']['n_trades']} 筆）"
                         f"{'' if x['passed'] else '  ✗'}")
    else:
        lines.append("  門 3 成本壓力：未查")
    g4 = g["4"]
    if g4["status"] != "unchecked":
        head = (f"  門 4 參數鄰域：{STATUS_TEXT[g4['status']]}——" + (g4.get("note") or
                f"{g4['n_positive']}/{g4['n_neighbors']} 個鄰居每筆期望 > 0（比例 {g4['ratio']:.0%}，門檻 ≥ {g4['threshold_ratio']:.0%}），"
                f"{g4['n_below_floor']} 個低於 {_f(g4['floor_pips'])} 點"))
        lines.append(head)
        for x in g4["neighbors"]:
            lines.append(f"    {x['param']} {x['default']} → {x['value']}：每筆期望 {_f(x['metrics']['expectancy_pips'])} 點"
                         f"（{x['metrics']['n_trades']} 筆）{'  ✗低於下限' if x['below_floor'] else ''}")
    else:
        lines.append("  門 4 參數鄰域：未查")
    g5 = g["5"]
    if g5["status"] != "unchecked":
        lines.append(f"  門 5 驗證段：{STATUS_TEXT[g5['status']]}——{g5['n_trades']} 筆（門檻 ≥ {g5['threshold_trades']}），"
                     f"每筆期望 {_f(g5['expectancy_pips'])} 點"
                     + ("（沿用 " + g5["ran_at"] + " 的結果）" if g5.get("reused") else ""))
    else:
        lines.append("  門 5 驗證段：未查（沒有動用驗證段）")
    if rec.get("correlation"):
        lines.append(f"  相關性：{rec['correlation'].get('label')}")
    lines.append(f"  耗時：這個策略的回測計算 {rec.get('run_seconds')} 秒（命中緩存的不算）；"
                 f"本批耗時 {rec['elapsed_seconds']} 秒（同批策略並行，牆鐘時間共用）")
    return "\n".join(lines)
