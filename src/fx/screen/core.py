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

from . import batch_state
from .runs import RunSpec, run_many

RECORD_NAME = "篩選記錄.json"
SUMMARY_NAME = "_篩選總表.json"
GATE_NAMES = {1: "筆數", 2: "基準為正", 3: "成本壓力", 4: "參數鄰域", 5: "驗證段"}
SCREEN_FILES = ["src/fx/screen/core.py", "src/fx/screen/runs.py", "src/fx/screen/corr.py",
                "src/fx/screen/remote.py", "src/fx/screen/remote_worker.py", "src/fx/backtest/disk_market.py",
                "src/fx/backtest/simulation.py",
                "src/fx/screen/audit.py", "src/fx/web/market_cache.py", "src/fx/data/cache_files.py",
                "src/fx/data/cot.py", "src/fx/data/cot_live.py", "src/fx/data/cot_extension.py",
                "src/fx/data/cot_index.py", "src/fx/data/cot_context.py", "src/fx/data/cot_prefix.py",
                "src/fx/screen/v2_second_round.py", "src/fx/screen/holdout_cost.py",
                "src/fx/inbox/cot_eligibility.py", "src/fx/stratgen/warmup.py",
                "src/fx/data/config.py", "src/fx/inbox/dependencies.py", "src/fx/inbox/ingest.py",
                "src/fx/inbox/extract.py", "src/fx/inbox/packet.py", "src/fx/inbox/scan.py",
                "src/fx/genflow/state.py", "src/fx/strategies/loader.py", "src/fx/stratgen/freeze.py"]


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
    if result.get("balance_depletion"):
        out["balance_depletion"] = result["balance_depletion"]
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


def positive_expectancy(scores: dict) -> bool:
    expectancy = scores.get("expectancy_pips")
    return not scores.get("balance_depletion") and expectancy is not None and expectancy > 0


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
def _file_lock(path: Path, *, shared: bool = False, read_only: bool = False):
    import fcntl

    if read_only:
        try:
            handle = path.open("rb")
        except FileNotFoundError:
            # Every writer creates this lock before changing its ledger. A
            # first writer during this read makes the preview stale.
            yield
            if path.exists():
                raise OSError("驗證使用紀錄正在更新，請重新核對")
            return
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a")
    with handle as stream:
        fcntl.flock(stream, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def _log_uses(path: Path, t: Target) -> int:
    return validation_use_count(path, t.code, t.sheet_sha256, t.code_sha256)


def validation_use_count(path: Path, code: str, sheet_sha256: str, code_sha256: str, *, read_only=False) -> int:
    with _file_lock(_validation_lock_dir(path) / "ledger.lock", shared=True, read_only=read_only):
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    n = 0
    for line in lines:
        f = line.split("\t")
        if len(f) >= 5 and (f[1], f[3], f[4]) == (code, sheet_sha256, code_sha256):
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


def _stored_record(code_dir: Path) -> dict | None:
    p = Path(code_dir) / RECORD_NAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _pending_score(record, batch, kind):
    record["pending_batch_sha256"] = batch
    record["statistical_passed"] = _v2_statistical_passed(record, kind)
    record["passed"] = record["first_round_passed"] = record["candidate_passed"] = False
    gate = "A4" if kind == "A" else "correlation"
    status = "pending_cohort" if record["statistical_passed"] else "not_reached"
    reason = "等待同批策略完成首輪後比較相關性" if record["statistical_passed"] else "前置統計未通過"
    record["cohort"] = {"status": status, "candidate": False, "reason": reason}
    record["gates"][gate] = dict(record["cohort"])
    if kind == "B":
        record["correlation"] = dict(record["cohort"])
    if record["statistical_passed"]:
        record["stopped_at"] = gate


def record_batch_status(code_dir, record, *, cancellations=None, show_publication=True):
    if isinstance(record, dict):
        state_root = code_dir.parent.parent / ".cache"
        published = record.get("published_batch_sha256")
        if published and batch_state.publication(state_root, published).get("state") == "publishing":
            _pending_score(record, published, record["lineage"]["classification"])
        if digest := record.get("pending_batch_sha256"):
            if cancellations is None:
                cancelled = batch_state.cancellation_requested(state_root, digest)
            else:
                if digest not in cancellations:
                    cancellations[digest] = batch_state.cancellation_requested(state_root, digest)
                cancelled = cancellations[digest]
            if cancelled:
                return batch_state.mark_cancelled(record, digest)
        if show_publication and record.get("ruleset_id") == "two_round_v2" and record.get("candidate_passed"):
            from .v2_correlation import SYMBOL_RE
            kind = (record.get("lineage") or {}).get("classification")
            symbol = record.get("symbol")
            if isinstance(symbol, str) and SYMBOL_RE.fullmatch(symbol) and kind in ("A", "B"):
                if batch_state.cohort_publisher(state_root, _cohort_dir(), symbol, kind):
                    # This independent member's new pointer is provisional until every pointer is written.
                    record["passed"] = record["first_round_passed"] = record["candidate_passed"] = False
                    gate = "A4" if kind == "A" else "correlation"
                    record["cohort"] = {"status": "pending_cohort", "candidate": False, "reason": "同組候選裁定發布中"}
                    record["gates"][gate] = dict(record["cohort"])
                    if kind == "B":
                        record["correlation"] = dict(record["cohort"])
    return record


def read_record(code_dir: Path) -> dict | None:
    return record_batch_status(Path(code_dir), _stored_record(code_dir))


# ── 主流程 ──────────────────────────────────────────────
def screen_config(cfg: dict | None = None) -> dict:
    if cfg is None:
        from ..data import config as data_config
        cfg = data_config.settings()["screen"]
    from .pregate import config as pregate_config
    # Validate even when disabled, then keep the policy outside serialized scoring
    # config so RunSpec and submission fingerprints remain stable.
    pregate_config(cfg)
    result = dict(cfg)
    result.pop("pregate", None)
    return result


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
    screen_authorization: dict | None = None
    pregate: dict | None = None


def _spec(ctx: Ctx, t: Target, seg: str, params: dict, mode: str, spread, slip, label: str,
          cacheable=True) -> RunSpec:
    a, b = ctx.ranges[seg]
    days = int(ctx.warmup_days)
    if days:  # 市況報告明確限定不預載，不得探查更早年度。
        from ..stratgen.warmup import resolve
        days = resolve(t.dir, a, days, data_dir=ctx.data_dir, symbol=t.symbol, variants=[params]).days
    authorization = getattr(ctx, "screen_authorization", None)
    if authorization is not None:
        authorization = {**authorization, "warmup_days": days}
    return RunSpec(code=t.code, code_dir=str(t.dir), sheet_sha256=t.sheet_sha256, code_sha256=t.code_sha256,
                   deps_combined=ctx.system["deps_combined"], symbol=t.symbol, spec=dict(ctx.symbols[t.symbol]),
                   timeframe=t.timeframe, start=a.isoformat(), end=b.isoformat(), params=dict(params),
                   cost_mode=mode, spread_pips=None if spread is None else float(spread),
                   slippage_pips=float(slip), lots=float(ctx.cfg["lots"]), warmup_days=days,
                   data_dir=str(ctx.data_dir), segments=ctx.segments, initial_balance=float(ctx.initial_balance),
                   cacheable=cacheable, label=f"{t.code} {label}", system_combined=ctx.system["combined"],
                   screen_authorization=authorization)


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
        g2 = {"id": 2, "name": GATE_NAMES[2], "status": "pass" if positive_expectancy(m) else "fail",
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
            rows[t.code].append({**tier, "metrics": m, "passed": positive_expectancy(m)})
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
            rows[t.code].append({**n, "metrics": m, "positive": positive_expectancy(m)})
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
        worker = os.environ.get("FX_SCREEN_WORKER", "local")
        specs = [_spec(ctx, t, "validate", t.defaults, "data", None, 0.0, "驗證段", cacheable=False)
                 for t in to_run]
        created = set()
        if worker != "local":
            from .remote import preflight_validation
            preflight_validation(worker, specs)
            for t in to_run:
                if _mark_validation_pending(log, t):
                    created.add(t.code)
        try:
            res = run_many(specs, workers=ctx.workers, cache_dir=None, progress=P)
        except BaseException as exc:
            if created:
                _release_unstarted_markers(log, to_run, created, exc, P)
            raise
        for t, r in zip(to_run, res):
            tally(t.code, r)
            m = metrics(r, ctx.symbols[t.symbol], cfg["lots"])
            ok = m["n_trades"] >= thr and positive_expectancy(m)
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
        _fsync_dirs(p.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return p


def make_ctx(*, cfg=None, segments=None, symbols=None, data_dir=None, cache_dir=None, workers=None,
             progress=print, pregate_cfg=None) -> Ctx:
    from ..data import config
    st = config.settings()
    raw_cfg = st["screen"] if cfg is None else cfg
    from .pregate import config as pregate_config
    policy = pregate_config(raw_cfg if pregate_cfg is None else pregate_cfg)
    cfg = dict(raw_cfg)
    cfg.pop("pregate", None)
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
               progress=progress, pregate=policy)


def submission_snapshot(*, cfg=None, segments=None, path=None) -> dict:
    """Capture rules plus the legacy inputs that a queued request must keep using."""
    from ..data import config
    from .v2_rules import submission_snapshot as capture

    st = config.settings()
    return capture(screen_config(cfg if cfg is not None else st["screen"]),
                   segments if segments is not None else st["segments"], path)


def legacy_submission_snapshot(*, cfg=None, segments=None, path=None) -> dict:
    """Build a legacy-only snapshot for jobs submitted by a pre-snapshot controller."""
    from ..data import config
    from .v2_rules import LEGACY_RULESET_ID, canonical_hash, load_rules

    st = config.settings()
    rules = load_rules(path).as_dict()
    rules.update(ruleset_id=LEGACY_RULESET_ID, enabled=False, mode="legacy")
    payload = {"rules": rules,
               "legacy": {"config": screen_config(cfg if cfg is not None else st["screen"]),
                          "segments": segments if segments is not None else st["segments"]}}
    payload["snapshot_sha256"] = canonical_hash(payload)
    return payload


def validate_submission_snapshot(snapshot: dict) -> dict:
    """Validate persisted submission data before it can choose a rules route."""
    from .v2_rules import LEGACY_RULESET_ID, canonical_hash, validate_rules

    if not isinstance(snapshot, dict) or set(snapshot) != {"rules", "legacy", "snapshot_sha256"}:
        raise ScreenRefused("篩選規則快照格式無效；請重新提交任務")
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    if snapshot.get("snapshot_sha256") != canonical_hash(body):
        raise ScreenRefused("篩選規則快照指紋不符；請重新提交任務")
    rules, legacy = snapshot.get("rules"), snapshot.get("legacy")
    if not isinstance(rules, dict) or not isinstance(legacy, dict):
        raise ScreenRefused("篩選規則快照內容無效")
    if set(legacy) != {"config", "segments"} or not isinstance(legacy["config"], dict) or not isinstance(legacy["segments"], dict):
        raise ScreenRefused("篩選舊規則快照內容無效")
    if canonical_hash(rules.get("config")) != rules.get("config_sha256"):
        raise ScreenRefused("篩選設定指紋不符；請重新提交任務")
    try:
        validate_rules(rules["config"])
    except (TypeError, ValueError) as exc:
        raise ScreenRefused(f"篩選規則設定無效：{exc}") from None
    mode = rules.get("mode")
    if mode == "legacy":
        if rules.get("ruleset_id") != LEGACY_RULESET_ID or rules.get("enabled") is not False:
            raise ScreenRefused("舊規則快照標記不一致")
    elif mode == "v2":
        if (rules.get("ruleset_id") != rules["config"].get("ruleset_id")
                or rules.get("enabled") is not True or rules["config"].get("enabled") is not True):
            raise ScreenRefused("v2 規則快照標記不一致")
    else:
        raise ScreenRefused("篩選規則版本無法辨識")
    return snapshot


def _screen_locked(code_dirs: list[Path], *, ctx: Ctx, rerun=False, validation_log=None, summary_path=None,
                   tune_only: bool = False, expected_version: int | None = None,
                   expected_fingerprint: tuple[str, str] | None = None,
                   rules_submission: dict | None = None) -> dict:
    """篩選一批策略並寫各自的篩選記錄；給 summary_path 時另做相關性並寫總表。

    返回 {"records": {代號: 記錄}, "refused": {代號: 原因}, "summary": 總表或 None}。
    """
    from .corr import correlation_summary
    from .legacy_review import legacy_formal_screen_blocker
    from ..stratgen.freeze import read_freeze
    targets, refused, skipped = [], {}, {}
    for d in code_dirs:
        try:
            if expected_fingerprint is not None and (d.is_symlink() or any(
                    (d / name).is_symlink() for name in ("規則單.md", "strategy.py", "凍結.json", RECORD_NAME))):
                raise ScreenRefused(f"{d.name}：策略篩選文件不能是符號鏈結")
            target = load_target(d, ctx.symbols, expected_version=expected_version,
                                 expected_fingerprint=expected_fingerprint)
            if not tune_only:
                current_freeze = (read_freeze(target.dir) or {}).get("current")
                if reason := legacy_formal_screen_blocker(target.dir, current_freeze):
                    raise ScreenRefused(reason)
            from .tune_gate import untuned_b_reason
            if (why := untuned_b_reason(target.dir, target.version)):
                raise ScreenRefused(f"{target.code}：{why}")
            if expected_version is not None:
                current = read_record(target.dir)
                same = (current and current.get("version") == target.version
                        and current.get("sheet_sha256") == target.sheet_sha256
                        and current.get("code_sha256") == target.code_sha256)
                if same:
                    return {"records": {target.code: current}, "refused": {}, "summary": None}
            if getattr(ctx, "pregate", None) and ctx.pregate.get("mode") != "off":
                from .pregate import check_target
                verdict = check_target(target, option=ctx.pregate, tune_range=ctx.ranges["tune"],
                                       data_dir=ctx.data_dir, progress=ctx.progress)
                if (ctx.pregate.get("mode") == "enforce" and verdict is not None
                        and verdict.get("status") == "low"):
                    skipped[target.code] = {**verdict, "version": target.version,
                                            "sheet_sha256": target.sheet_sha256,
                                            "code_sha256": target.code_sha256}
                    continue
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
        if rules_submission is not None:
            rec["ruleset_id"] = rules_submission["rules"]["ruleset_id"]
            rec["rules_hash"] = rules_submission["rules"]["config_sha256"]
            rec["submission_snapshot_sha256"] = rules_submission["snapshot_sha256"]
        records[code] = rec
        if not tune_only:
            t = next(t for t in targets if t.code == code)
            write_record(t.dir, rec)
            if rec["gates"]["5"]["status"] in ("pass", "fail"):
                log = validation_log_path(validation_log)
                validation_pending_path(log, t.code, t.sheet_sha256, t.code_sha256).unlink(missing_ok=True)
    summary = None
    if summary_path is not None and not tune_only and (targets or not skipped):
        summary = correlation_summary(targets, out, refused, ctx)
        from ..backtest.ledger import _jsonable
        Path(summary_path).write_text(json.dumps(_jsonable(summary), ensure_ascii=False, indent=1) + "\n",
                                      encoding="utf-8")
        for code, rec in records.items():                 # 相關性結論也寫回各自的記錄
            rec["correlation"] = summary["strategies"][code].get("correlation")
            write_record(next(t.dir for t in targets if t.code == code), rec)
    result = {"records": records, "refused": refused, "summary": summary}
    if skipped:
        result["skipped"] = skipped
    return result


def _v2_statistical_passed(record: dict, classification: str, rules_config=None) -> bool:
    gates = record.get("gates") or {}
    if classification == "A":
        if not all((gates.get(key) or {}).get("status") == "pass" for key in ("A1", "A2", "A3")):
            return False
        if rules_config is not None:
            from .v2_rules import a_validation_gate
            if (a_validation_gate(rules_config) is not None) != ("A5" in gates):
                raise ScreenRefused(f"{record.get('code')}：A5 驗證紀錄與送篩時的規則版本不符")
        return "A5" not in gates or (gates["A5"] or {}).get("status") == "pass"
    return all((gates.get(str(key)) or {}).get("status") == "pass" for key in range(1, 6))


def _v2_anchor_series(cohort_dir: Path, classification: str, window: dict,
                      strategies_dir: Path) -> dict | None:
    # The anchor series must cover the compared class's window. Revision 2 judges A on
    # b_tune, so A then uses the six-year (B6) anchor; each file is window-checked below.
    preferred = ("A9", "B6") if classification == "A" else ("B6",)
    for suffix in preferred:
        found = _v2_anchor_file(cohort_dir / f"fixed-legacy-anchor-XAUUSD-{suffix}.json", window, strategies_dir)
        if found is not None:
            return found
    return None


def _v2_anchor_file(path: Path, window: dict, strategies_dir: Path) -> dict | None:
    from .v2_correlation import LEGACY_ANCHOR

    if not path.is_file() or path.is_symlink():
        return None
    try:
        anchor = json.loads(path.read_text(encoding="utf-8"))
        anchor_dir = strategies_dir / LEGACY_ANCHOR
        anchor_freeze = json.loads((anchor_dir /
                                    "凍結.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    current = anchor_freeze.get("current") if isinstance(anchor_freeze, dict) else None
    from ..stratgen.freeze import freeze_status
    status = freeze_status(anchor_dir)
    if status.get("status") != "frozen" or status.get("deps_changed"):
        return None
    if (not isinstance(anchor, dict) or anchor.get("code") != LEGACY_ANCHOR
            or anchor.get("symbol") != "XAUUSD"
            or _utc(anchor.get("series_start")) != _utc(window.get("start"))
            or _utc(anchor.get("series_end_exclusive")) != _utc(window.get("end_exclusive"))
            or not isinstance(current, dict)
            or anchor.get("sheet_sha256") != current.get("sheet_sha256")
            or anchor.get("code_sha256") != current.get("code_sha256")
            or anchor.get("freeze_trades_sha256") != current.get("trades_sha256")):
        return None
    payload_hash = anchor.get("payload_sha256")
    unsigned = {key: value for key, value in anchor.items() if key != "payload_sha256"}
    if (not isinstance(payload_hash, str)
            or hashlib.sha256(json.dumps(unsigned, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode("utf-8")).hexdigest() != payload_hash):
        return None
    from .v2_correlation import _series_payload
    try:
        _, series_hash = _series_payload(anchor, _utc(window["start"]), _utc(window["end_exclusive"]),
                                         label="fixed legacy anchor")
    except (TypeError, ValueError, KeyError):
        return None
    if anchor.get("series_sha256") != series_hash:
        return None
    return {"code": LEGACY_ANCHOR, "series_start": anchor["series_start"],
            "series_end_exclusive": anchor["series_end_exclusive"],
            "daily": anchor.get("daily"), "source": anchor.get("source") or "verified_correlation_cache"}


def _publish_v2_cohort(artifact, record_updates, cohort_dir):
    from .v2_correlation import publish_cohort_locked
    publish_cohort_locked(artifact, cohort_dir=cohort_dir)
    for directory, record in record_updates:
        write_record(directory, record)


def _finalize_v2_cohorts(records_to_write: dict[str, tuple[Path, dict]], *, rules: dict,
                         strategies_dir: Path, summary_path: Path | None,
                         release_batch: str | None = None, rebuild_comparisons=(), recovery_batch=None,
                         prepared=None) -> tuple[dict[str, dict], dict | None]:
    """Rebuild same-symbol/class cohorts and persist pointers under the shared lock."""
    from .legacy_review import record_qualification_matches, screen_metadata
    from .v2_correlation import CorrelationCohortError, cohort_lock, prepare_cohort_locked

    cohort_dir = _cohort_dir()
    cohort_dir.mkdir(parents=True, exist_ok=True)

    symbols_classes = set(rebuild_comparisons)
    for directory, record in records_to_write.values():
        if record.get("cancelled_batch_sha256") or (
                record.get("pending_batch_sha256") and record["pending_batch_sha256"] != release_batch):
            continue
        classification = (record.get("lineage") or {}).get("classification")
        if classification in ("A", "B") and isinstance(record.get("symbol"), str):
            symbols_classes.add((record["symbol"], classification))
            record["statistical_passed"] = _v2_statistical_passed(record, classification, rules["config"])
            record["candidate_passed"] = False
            record["passed"] = False
            record["first_round_passed"] = False

    results: dict[str, dict] = {}
    all_records: dict[Path, dict] = {}

    for symbol, classification in sorted(symbols_classes):
        window_name = rules["config"]["correlation_cohort"]["windows"][classification]
        interval = rules["config"]["intervals"][window_name]
        window = {"start": interval["start"], "end_exclusive": interval["end_exclusive"]}
        with cohort_lock(symbol, classification, cohort_dir=cohort_dir):
            owner = batch_state.cohort_publisher(strategies_dir.parent / ".cache", cohort_dir, symbol, classification)
            if owner and owner not in (release_batch, recovery_batch):
                if release_batch:
                    raise BlockingIOError("同組已有首輪裁定待完成，請稍後按原批次重試")
                continue
            # The full read → recompute → publish → pointer update is one critical section.
            for _, (directory, record) in records_to_write.items():
                if (release_batch is None and not record.get("pending_batch_sha256")
                        and (record.get("lineage") or {}).get("classification") == classification
                        and record.get("symbol") == symbol):
                    current = read_record(directory) or {}
                    if not (current.get("pending_batch_sha256") or current.get("cancelled_batch_sha256")):
                        write_record(directory, record)
            all_records = {}
            cancellations = {}
            for directory in sorted(p for p in strategies_dir.iterdir() if p.is_dir()):
                value = record_batch_status(directory, _stored_record(directory), cancellations=cancellations, show_publication=False)
                if isinstance(value, dict):
                    all_records[directory] = value
            candidates, member_dirs = [], {}
            for directory, record in all_records.items():
                expected = records_to_write.get(directory.name)
                pending = record.get("pending_batch_sha256")
                if record.get("cancelled_batch_sha256") or (pending and (pending != release_batch or expected is None)):
                    continue
                if release_batch and expected and any(
                        record.get(k) != expected[1].get(k) for k in ("version", "sheet_sha256", "code_sha256")):
                    continue
                lineage = record.get("lineage") or {}
                if (record.get("ruleset_id") != rules["ruleset_id"]
                        or record.get("rules_hash") != rules["config_sha256"]
                        or record.get("symbol") != symbol
                        or lineage.get("classification") != classification):
                    continue
                try:
                    frozen = json.loads((directory / "凍結.json").read_text(encoding="utf-8"))
                    current = frozen.get("current") if isinstance(frozen, dict) else None
                except (OSError, ValueError):
                    continue
                if (not isinstance(current, dict) or current.get("version") != record.get("version")
                        or current.get("sheet_sha256") != record.get("sheet_sha256")
                        or current.get("code_sha256") != record.get("code_sha256")):
                    continue
                from ..stratgen.freeze import freeze_status
                status = freeze_status(directory)
                if status.get("status") != "frozen" or status.get("deps_changed"):
                    continue
                meta = screen_metadata(directory, current)
                family_id = record.get("family_id") or lineage.get("family_id")
                if (not isinstance(meta, dict) or meta.get("classification") != classification
                        or meta.get("family_id") != family_id or not record_qualification_matches(directory, record)):
                    continue
                stat_pass = _v2_statistical_passed(record, classification, rules["config"])
                raw_series = record.get("correlation_series") or {}
                series = None
                if (raw_series.get("start") is not None and raw_series.get("end_exclusive") is not None
                        and _utc(raw_series["start"]) == _utc(window["start"])
                        and _utc(raw_series["end_exclusive"]) == _utc(window["end_exclusive"])):
                    series = {"start": raw_series["start"], "end_exclusive": raw_series["end_exclusive"],
                              "daily": raw_series.get("daily"), "unit": raw_series.get("unit")}
                elif stat_pass:
                    raise CorrelationCohortError(f"{directory.name}: statistical pass has no cohort daily series")
                gates = record.get("gates") or {}
                ratio = None if classification == "A" else (gates.get("4") or {}).get("ratio")
                n_trades = ((gates.get("A1") or {}).get("n_trades", 0) if classification == "A"
                            else (gates.get("1") or {}).get("n_trades", 0))
                candidates.append({"code": directory.name,
                                   "version_id": f"{directory.name}:v{record.get('version')}",
                                   "family_id": family_id, "sheet_sha256": record.get("sheet_sha256"),
                                   "code_sha256": record.get("code_sha256"), "symbol": symbol,
                                   "statistical_passed": stat_pass, "ratio": ratio,
                                   "n_trades": n_trades, "series": series})
                member_dirs[directory.name] = (directory, record)
            if release_batch:
                expected_codes = {code for code, (_, saved) in records_to_write.items()
                                  if saved.get("symbol") == symbol and saved["lineage"]["classification"] == classification}
                if expected_codes - member_dirs.keys():
                    raise ScreenRefused("同批裁定時凍結版本或篩選資料已改變，請重新核對")
            anchor = (_v2_anchor_series(cohort_dir, classification, window, strategies_dir)
                      if symbol == "XAUUSD" else None)
            artifact = prepare_cohort_locked(symbol, classification, candidates,
                rules_hash=rules["config_sha256"], window=window, anchor=anchor,
                threshold=float(rules["config"]["A"]["A4"]["threshold"]), cohort_dir=cohort_dir)
            record_updates = []
            by_code = {row["code"]: row for row in artifact["members"]}
            for code, (directory, record) in member_dirs.items():
                previous = {**record, "gates": dict(record["gates"])}
                member = by_code[code]
                is_candidate = bool(member["candidate"])
                corr = artifact["correlations"].get(code) or {}
                record["statistical_passed"] = bool(member["statistical_passed"])
                if record.pop("pending_batch_sha256", None):
                    record["published_batch_sha256"] = release_batch
                record["candidate_passed"] = is_candidate
                record["passed"] = is_candidate
                record["first_round_passed"] = is_candidate
                if member["statistical_passed"]:
                    record["stopped_at"] = None
                record["cohort"] = {"cohort_id": artifact["cohort_id"], "rules_hash": artifact["rules_hash"],
                    "symbol": symbol, "classification": classification, "status": member["status"],
                    "candidate": is_candidate, "reason": member.get("reason"),
                    "selected_by": member.get("selected_by"), "pearson": corr.get("pearson"),
                    "window": artifact["window"]}
                if classification == "A":
                    gate_status = ("pass" if is_candidate else
                                   "redundant" if member["statistical_passed"] else "not_reached")
                    record["gates"]["A4"] = {"status": gate_status, "cohort_id": artifact["cohort_id"],
                        "candidate": is_candidate, "reason": member.get("reason"),
                        "selected_by": member.get("selected_by"), "pearson": corr.get("pearson")}
                else:
                    record["gates"]["correlation"] = {"status": member["status"],
                        "cohort_id": artifact["cohort_id"], "candidate": is_candidate,
                        "reason": member.get("reason"), "selected_by": member.get("selected_by"),
                        "pearson": corr.get("pearson")}
                    record["correlation"] = dict(record["gates"]["correlation"])
                if previous != record:
                    record_updates.append((directory, record))
                results[code] = record
            if prepared is None:
                _publish_v2_cohort(artifact, record_updates, cohort_dir)
            else:
                prepared.append((artifact, record_updates))

    return results, None


def _cohort_dir():
    from ..data import config
    raw = (config.settings().get("screen_v2") or {}).get("cohort_dir") or "data/screen_v2/cohorts"
    return config.ROOT / raw


def cancel_batch_scores(strategies_dir, digest, codes, *, plan_id=None):
    """Persist cancellation first so an in-flight worker can finish its statistics safely."""
    from .v2_correlation import CODE_RE

    state_root = strategies_dir.parent / ".cache"
    with batch_state.batch_lock(state_root, digest):
        publication = batch_state.publication(state_root, digest)
        incomplete = publication.get("state") == "publishing"
        versions, owned_codes = {}, set()
        for code in codes:
            if not isinstance(code, str) or not CODE_RE.fullmatch(code):
                continue
            directory = strategies_dir / code
            path = directory / "凍結.json"
            if directory.is_symlink() or path.is_symlink():
                continue
            record = _stored_record(directory) or {}
            if digest in (record.get("pending_batch_sha256"), record.get("published_batch_sha256"),
                          record.get("cancelled_batch_sha256")):
                owned_codes.add(code)
                identity = record
            else:
                if plan_id:
                    flow_path = directory / "流程狀態.json"
                    if not flow_path.is_file() or flow_path.is_symlink():
                        continue
                    flow = json.loads(flow_path.read_text(encoding="utf-8"))
                    if (flow.get("origin") or {}).get("plan") != plan_id:
                        continue
                identity = (json.loads(path.read_text(encoding="utf-8")).get("current") or {}) if path.is_file() else {}
            if type(identity.get("version")) is int and all(identity.get(k) for k in ("sheet_sha256", "code_sha256")):
                versions[code] = {k: identity[k] for k in ("version", "sheet_sha256", "code_sha256")}
        members = batch_state.remember_cancellation(state_root, digest, versions, seal=True)
        results = {}
        for code in owned_codes | set(members) | set(publication.get("versions", {})):
            directory = strategies_dir / code
            record = _stored_record(directory)
            if not record:
                continue
            if record.get("pending_batch_sha256") == digest or (incomplete and record.get("published_batch_sha256") == digest):
                batch_state.mark_cancelled(record, digest)
                record.pop("published_batch_sha256", None)
                write_record(directory, record)
            if record.get("cancelled_batch_sha256") == digest:
                results[code] = record
            elif (publication.get("state") == "published" and code in publication["versions"]
                  and record.get("version") == publication["versions"][code]):
                from ..stratgen.freeze import freeze_status
                from .v2_correlation import is_current_candidate
                frozen = freeze_status(directory)
                if frozen.get("status") != "frozen" or frozen.get("deps_changed") or any(
                        frozen.get(k) != record.get(k) for k in ("version", "sheet_sha256", "code_sha256")):
                    continue
                if record.get("first_round_passed"):
                    valid, _ = is_current_candidate(code, record["symbol"], record["family_id"],
                        f"{code}:v{record['version']}", record["rules_hash"], strategies_dir=strategies_dir,
                        cohort_dir=_cohort_dir())
                    if not valid:
                        continue
                results[code] = record
        if incomplete:
            from .v2_correlation import _atomic_text, cohort_lock
            for symbol, kind, rules_hash in publication["comparisons"]:
                cohort_dir = _cohort_dir()
                with cohort_lock(symbol, kind, cohort_dir=cohort_dir):
                    artifact = cohort_dir / f"{symbol}-{kind}.json"
                    if batch_state.cohort_publisher(state_root, cohort_dir, symbol, kind) != digest or not artifact.is_file():
                        continue
                    current = json.loads(artifact.read_text(encoding="utf-8"))
                    if current.get("rules_hash") != rules_hash:
                        continue
                    previous = publication.get("superseded_artifacts", {}).get(artifact.name)
                    if previous is not None:
                        # Prior-rule records were never rewritten. New-rule independent peers had no
                        # effective decision in that artifact; preserve their scores for later adjudication.
                        for item in current["members"]:
                            directory = strategies_dir / item["code"]
                            peer = _stored_record(directory)
                            if (peer and peer.get("rules_hash") == rules_hash
                                    and (peer.get("cohort") or {}).get("cohort_id") == current["cohort_id"]):
                                _pending_score(peer, digest, kind)
                                peer.pop("pending_batch_sha256")
                                write_record(directory, peer)
                        _atomic_text(artifact, previous)
                    else:
                        rules = {"config": publication["configs"][rules_hash], "config_sha256": rules_hash,
                                 "ruleset_id": "two_round_v2"}
                        _finalize_v2_cohorts({}, rules=rules, strategies_dir=strategies_dir, summary_path=None,
                                             rebuild_comparisons=[(symbol, kind)], recovery_batch=digest)
            batch_state.save_publication(state_root, digest, {"state": "cancelled"})
        return results


def pending_batch_scores(strategies_dir: Path, digest: str) -> dict:
    """Stored first-round scores still waiting for this batch's adjudication."""
    from .v2_correlation import CODE_RE
    result = {}
    if not batch_state.valid_digest(digest):
        return result
    for directory in sorted(p for p in Path(strategies_dir).iterdir() if p.is_dir() and CODE_RE.fullmatch(p.name)):
        if directory.is_symlink() or (directory / RECORD_NAME).is_symlink():
            continue
        record = _stored_record(directory)
        if isinstance(record, dict) and record.get("pending_batch_sha256") == digest:
            result[directory.name] = record
    return result


def release_pending_scores(strategies_dir: Path, digest: str, codes, *, reason: str) -> dict:
    """Re-queue pending scores of a stopped batch (review 2026-12-06 #8).

    The statistical result, lineage and validation evidence are kept; only the binding to the
    stopped batch is removed, so the score is adjudicated by the next cohort decision for its
    symbol/class instead of staying pending forever. Never marks a score as passed.
    """
    state_root = Path(strategies_dir).parent / ".cache"
    released = {}
    with batch_state.batch_lock(state_root, digest):
        if batch_state.publication(state_root, digest).get("state") == "publishing":
            raise ScreenRefused("此批次的首輪裁定正在發布，請先完成或取消原批次")
        for code in codes:
            directory = Path(strategies_dir) / code
            record = _stored_record(directory)
            if not isinstance(record, dict) or record.get("pending_batch_sha256") != digest:
                continue
            record.pop("pending_batch_sha256", None)
            record["released_batch_sha256"] = digest
            record["passed"] = record["first_round_passed"] = record["candidate_passed"] = False
            outcome = {"status": "pending_cohort" if record.get("statistical_passed") else "not_reached",
                       "candidate": False, "reason": reason}
            record["cohort"] = outcome
            kind = (record.get("lineage") or {}).get("classification")
            if kind in ("A", "B") and isinstance(record.get("gates"), dict):
                record["gates"]["A4" if kind == "A" else "correlation"] = dict(outcome)
                if kind == "B":
                    record["correlation"] = dict(outcome)
            write_record(directory, record)
            released[code] = record
    return released


def _published_batch_decisions(groups, artifacts, configs):
    """A committed retry observes current pointers under the cohort locks."""
    from .legacy_review import record_qualification_matches

    result = {}
    for digest, group in groups.items():
        for code, (directory, original) in group.items():
            symbol, kind = original["symbol"], original["lineage"]["classification"]
            artifact, members = artifacts[symbol, kind]
            record = _stored_record(directory) or {}
            pointer, member = record.get("cohort") or {}, members.get(code) or {}
            family = original.get("family_id") or original["lineage"]["family_id"]
            expected_member = {"version_id": f"{code}:v{original['version']}", "family_id": family,
                               "sheet_sha256": original["sheet_sha256"], "code_sha256": original["code_sha256"]}
            candidate = member.get("candidate")
            if (any(record.get(k) != original.get(k) for k in ("code", "version", "sheet_sha256", "code_sha256",
                                                                "symbol", "ruleset_id", "rules_hash", "lineage", "family_id"))
                    or any(member.get(k) != v for k, v in expected_member.items())
                    or any(pointer.get(k) != artifact[k] for k in ("cohort_id", "symbol", "classification", "rules_hash"))
                    or record.get("pending_batch_sha256") or record.get("cancelled_batch_sha256")
                    or type(candidate) is not bool or pointer.get("status") != member.get("status")
                    or pointer.get("candidate") is not candidate
                    or record.get("statistical_passed") is not member.get("statistical_passed")
                    or _v2_statistical_passed(record, kind, configs[digest]) is not member.get("statistical_passed")
                    or any(record.get(k) is not candidate for k in ("passed", "first_round_passed", "candidate_passed"))
                    or not record_qualification_matches(directory, record)):
                raise ScreenRefused(f"{code}：已發布的首輪裁定與現行名單無法核對")
            result[code] = record
    return result


def finalize_batch_cohorts(strategies_dir: Path, batch_sha256: str, versions: dict) -> dict:
    """Reconcile all requested frozen scores and the whole affected cohort, including retries."""
    from ..stratgen.freeze import freeze_status, read_freeze
    from .legacy_review import screen_metadata
    from . import v2_rules
    from .v2_correlation import CODE_RE, SYMBOL_RE, _artifact_integrity, cohort_lock

    if not versions:
        return {}
    state_root = strategies_dir.parent / ".cache"
    with batch_state.batch_lock(state_root, batch_sha256), ExitStack() as locks:
        if batch_state.cancellation_requested(state_root, batch_sha256):
            raise ScreenRefused("批次已取消，首輪結果不再裁定")
        groups, comparisons, configs = {}, {}, {}
        for code, version in versions.items():
            if not isinstance(code, str) or not CODE_RE.fullmatch(code):
                raise ScreenRefused("同批裁定的策略代號無法核對")
            directory = strategies_dir / code
            record = read_record(directory)
            if (not record or type(version) is not int or record.get("version") != version
                    or record.get("code") != code or record.get("cancelled_batch_sha256")
                    or record.get("pending_batch_sha256") not in (None, batch_sha256)):
                raise ScreenRefused(f"{code}：待同批裁定的版本或批次無法核對")
            current = (read_freeze(directory) or {}).get("current") or {}
            status = freeze_status(directory)
            lineage = record.get("lineage") or {}
            family = record.get("family_id") or lineage.get("family_id")
            kind, symbol = lineage.get("classification"), record.get("symbol")
            meta = screen_metadata(directory, current) or {}
            if (directory.is_symlink() or status.get("status") != "frozen" or status.get("deps_changed")
                    or any(current.get(k) != record.get(k) for k in ("version", "sheet_sha256", "code_sha256"))
                    or not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or kind not in ("A", "B")
                    or meta.get("classification") != kind or not family or meta.get("family_id") != family):
                raise ScreenRefused(f"{code}：同批裁定的分類或凍結版本無法核對")
            digest = record.get("rules_hash")
            if not batch_state.valid_digest(digest) or record.get("ruleset_id") != "two_round_v2":
                raise ScreenRefused(f"{code}：首輪規則版本無法核對")
            config = (record.get("rules_snapshot") or {}).get("rules_config") or record.get("config")
            if config is not None:
                if (not isinstance(config, dict) or v2_rules.canonical_hash(config) != digest
                        or record["ruleset_id"] != config.get("ruleset_id")):
                    raise ScreenRefused(f"{code}：首輪規則快照無法核對")
                if digest not in configs:
                    try:
                        v2_rules.validate_rules(config)
                    except ValueError as exc:
                        raise ScreenRefused(f"{code}：首輪原規則快照無法核對") from exc
                    configs[digest] = config
            comparison = symbol, kind
            if comparisons.setdefault(comparison, digest) != digest:
                raise ScreenRefused("同一批次同品種與分類的篩選規則不同，無法一起裁定")
            groups.setdefault(digest, {})[code] = (directory, record)
        for digest in groups:
            if digest not in configs:
                current_rules = v2_rules.load_rules()
                if current_rules.config_sha256 != digest:
                    raise ScreenRefused("首輪原規則快照無法核對")
                configs[digest] = current_rules.config
        cohort_dir = _cohort_dir()
        receipt = batch_state.publication(state_root, batch_sha256)
        if receipt.get("versions") is not None and receipt["versions"] != versions:
            raise ScreenRefused("原批次裁定的版本清單已改變")
        published = receipt.get("state") == "published"
        superseded_artifacts, current_artifacts = {}, {}
        for (symbol, kind), digest in sorted(comparisons.items()):
            locks.enter_context(cohort_lock(symbol, kind, cohort_dir=cohort_dir))
            owner = batch_state.cohort_publisher(state_root, cohort_dir, symbol, kind)
            if owner and owner != batch_sha256:
                raise BlockingIOError("同組已有首輪裁定待完成，請稍後按原批次重試")
            path = cohort_dir / f"{symbol}-{kind}.json"
            if path.is_symlink():
                raise ScreenRefused("同組候選名單不能是符號連結")
            # A completed historical batch must not replace a newer rules revision.
            owns_pending = any(r.get("pending_batch_sha256") == batch_sha256
                               and r["symbol"] == symbol and r["lineage"]["classification"] == kind
                               for _, r in groups[digest].values())
            if path.is_file():
                original = path.read_bytes().decode("utf-8")
                artifact = json.loads(original)
                if published:
                    if (not isinstance(artifact, dict) or not _artifact_integrity(artifact)
                            or (artifact.get("symbol"), artifact.get("classification"), artifact.get("rules_hash"))
                            != (symbol, kind, digest)):
                        raise ScreenRefused("既有首輪結果與目前同品種、同類候選使用的規則或名單不同")
                    current_artifacts[symbol, kind] = artifact, {row["code"]: row for row in artifact["members"]}
                    continue
                if artifact.get("rules_hash") != digest:
                    if (not owns_pending or v2_rules.load_rules().config_sha256 != digest
                            or not _artifact_integrity(artifact)
                            or (artifact.get("symbol"), artifact.get("classification")) != (symbol, kind)):
                        raise ScreenRefused("既有首輪結果與目前同品種、同類候選使用的規則不同")
                    superseded_artifacts[path.name] = original
            elif published:
                raise ScreenRefused("已發布批次的同組候選名單缺漏")
        if published:
            return _published_batch_decisions(groups, current_artifacts, configs)
        # Every affected cohort lock is held through validation, publication, and pointer writes.
        # A failed data check must leave existing candidates available across the entire batch.
        prepared, results = [], {}
        for digest, group in groups.items():
            rules = {"config": configs[digest], "config_sha256": digest, "ruleset_id": "two_round_v2"}
            try:
                written, _ = _finalize_v2_cohorts(group, rules=rules, strategies_dir=strategies_dir,
                                                  summary_path=None, release_batch=batch_sha256, prepared=prepared)
            except (TypeError, ValueError, KeyError) as exc:
                raise ScreenRefused(f"同批裁定的篩選證據無法核對：{exc}") from exc
            if group.keys() - written.keys():
                raise ScreenRefused("同批裁定時凍結版本或篩選資料已改變，請重新核對")
            results.update({code: written[code] for code in group})
        if not receipt:
            batch_state.save_publication(state_root, batch_sha256, {"state": "publishing", "versions": versions,
                "comparisons": [[symbol, kind, digest] for (symbol, kind), digest in comparisons.items()],
                "configs": configs, "superseded_artifacts": superseded_artifacts})
        for symbol, kind in comparisons:
            batch_state.own_cohort(cohort_dir, symbol, kind, batch_sha256)
        for artifact, record_updates in prepared:
            _publish_v2_cohort(artifact, record_updates, cohort_dir)
        batch_state.save_publication(state_root, batch_sha256, {"state": "published", "versions": versions})
        return results


def _screen_v2_locked(code_dirs: list[Path], *, ctx: Ctx, rerun=False, validation_log=None,
                      summary_path=None, expected_version=None, expected_fingerprint=None,
                      rules_submission: dict, request_id: str | None, runner) -> dict:
    """Reserve lineage N before invoking the isolated v2 scorer; fail closed without provenance."""
    from ..data import config
    from dataclasses import replace
    from .legacy_review import effective_metadata, record_qualification_matches
    from .v2_lineage import LineageError, LineageLedger
    from .v2_rules import canonical_hash

    ledger_path = config.settings().get("screen_v2", {}).get("family_ledger")
    if not ledger_path:
        raise ScreenRefused("v2 家族賬本尚未配置；沒有運行任何策略計算")
    ledger_path = Path(ledger_path)
    if not ledger_path.is_absolute():
        ledger_path = config.ROOT / ledger_path
    pregate_policy = getattr(ctx, "pregate", None) or {"mode": "off"}
    lazy_ledger = pregate_policy.get("mode") == "enforce"
    ledger = None if lazy_ledger else LineageLedger(ledger_path)
    rules = rules_submission["rules"]
    from ..operations.batches import BatchOperations
    batch_members = (BatchOperations.screen_members(Path(code_dirs[0]).parent.parent / ".cache")
                     if code_dirs else {})
    def owner(code):
        member = batch_members.get(code) or {}
        pinned = (os.environ.get("FX_SCREEN_BATCH_SHA256")
                  if len(code_dirs) == 1 and expected_version is not None and request_id else None)
        return pinned or member.get("batch")

    intervals = rules["config"]["intervals"]
    development = intervals["development"]
    b_tune = intervals["b_tune"]
    b_validate = intervals["b_validate"]
    holdout = intervals["holdout"]
    a9_enabled = (config.settings().get("screen_v2") or {}).get("remote_a9_enabled") is True
    a9_authorization = ({"protocol": "fx-screen-a9-v1", "stage": "first_round",
                        "classification": "A", "warmup_days": int(ctx.warmup_days),
                        "rules_submission": rules_submission}
                       if a9_enabled else None)

    def interval_pair(value):
        a = _utc(value["start"])
        b = _utc(value["end_exclusive"]) if value.get("end_exclusive") else None
        if b is None or not a < b:
            raise ScreenRefused("兩輪制開發/調參區間必須是完整UTC半開區間")
        return a, b

    def same_utc_segments(left, right):
        """Compare configured and approved segment boundaries independent of spelling."""
        from ..backtest.segments import segment_range
        try:
            return all(segment_range(left, name) == segment_range(right, name)
                       for name in ("tune", "validate", "holdout"))
        except (KeyError, TypeError, ValueError):
            return False

    def v2_context(tune_interval, validate_interval, *, classification, authorization=None):
        tune_pair, validate_pair = interval_pair(tune_interval), interval_pair(validate_interval)
        approved_segments = {
            "tune": [tune_pair[0].isoformat(), tune_pair[1].isoformat()],
            "validate": [validate_pair[0].isoformat(), validate_pair[1].isoformat()],
            "holdout": [holdout["start"], holdout["end_exclusive"]],
        }
        # Reuse the legacy spelling only for B when the host split is exactly the
        # approved split. The explicit RunSpec bounds remain authoritative; A and
        # nonmatching snapshots retain the original v2 segment map.
        segments = (ctx.segments if classification == "B" and
                    same_utc_segments(ctx.segments, approved_segments) else approved_segments)
        ranges = {"tune": tune_pair, "validate": validate_pair}
        if tune_interval is development:
            ranges["development"] = tune_pair
        return replace(ctx, segments=segments, ranges=ranges,
                       screen_authorization=authorization)

    from .v2_rules import a_first_batch_window, a_validation_gate
    class_ctx = {"B": v2_context(b_tune, b_validate, classification="B")}
    if a_first_batch_window(rules["config"]) == "b_tune":
        # Revision 2: A1-A4 on b_tune only. A9 remote authorization covers just those
        # cacheable first-batch runs; the once-only A5 validation run uses B's context.
        class_ctx["A"] = v2_context(b_tune, b_validate, classification="A", authorization=a9_authorization)
        if a_validation_gate(rules["config"]) is not None:
            class_ctx["A_validation"] = class_ctx["B"]
    else:
        class_ctx["A"] = v2_context(development, development, classification="A",
                                    authorization=a9_authorization)
    targets, refused, reservations, classifications, family_ids, existing, existing_targets = [], {}, {}, {}, {}, {}, {}
    legacy_qualifications = {}
    skipped = {}
    log = validation_log_path(validation_log)
    for d in code_dirs:
        try:
            target = load_target(d, ctx.symbols, expected_version=expected_version,
                                 expected_fingerprint=expected_fingerprint)
            from .tune_gate import untuned_b_reason
            if (why := untuned_b_reason(target.dir, target.version)):
                raise ScreenRefused(f"{target.code}：{why}")
            old = read_record(target.dir)
            same = (isinstance(old, dict) and old.get("version") == target.version
                    and old.get("sheet_sha256") == target.sheet_sha256
                    and old.get("code_sha256") == target.code_sha256)
            if same:
                if not record_qualification_matches(target.dir, old):
                    raise ScreenRefused("此版本首輪所綁定的補辦資格無法核實，請核對原始處置紀錄")
                if old.get("ruleset_id") == rules["ruleset_id"] and old.get("rules_hash") == rules["config_sha256"]:
                    existing[target.code] = old
                    existing_targets[target.code] = target
                else:
                    refused[target.code] = "此凍結版本已有篩選記錄；禁止依新規則重判，請升版後再送篩"
                continue
            digest = owner(target.code)
            if (batch_state.member_cancelled(batch_members.get(target.code), {"version": target.version,
                    "sheet_sha256": target.sheet_sha256, "code_sha256": target.code_sha256})
                    or (digest and batch_state.cancellation_requested(target.dir.parent.parent / ".cache", digest))):
                raise ScreenRefused("批次已取消，此凍結版本不再派發首輪")
            freeze = json.loads((target.dir / "凍結.json").read_text(encoding="utf-8"))
            current = freeze.get("current") if isinstance(freeze, dict) else None
            metadata = effective_metadata(target.dir, current)
            if "screen_v2" not in current:
                legacy_qualifications[target.code] = canonical_hash(metadata)
            family_id = metadata["family_id"]
            classification = metadata["classification"]
            evidence = metadata.get("source_evidence")
            uses_validation = classification == "B" or a_validation_gate(rules["config"]) is not None
            if uses_validation and (_log_uses(log, target) or validation_pending_path(
                    log, target.code, target.sheet_sha256, target.code_sha256).exists()):
                raise ScreenRefused(f"{target.code}：此凍結版本已用過驗證段（或上次使用中斷待核對），"
                                    "每個版本只能用一次；未預約家族、未計算")
            worker = os.environ.get("FX_SCREEN_WORKER", "local")
            policy = getattr(ctx, "pregate", None)
            if policy and policy.get("mode") != "off":
                from .pregate import check_target
                verdict = check_target(target, option=policy,
                                       tune_range=class_ctx[classification].ranges["tune"],
                                       data_dir=ctx.data_dir, progress=ctx.progress)
                if (policy.get("mode") == "enforce" and verdict is not None
                        and verdict.get("status") == "low"):
                    skipped[target.code] = {**verdict, "version": target.version,
                                            "sheet_sha256": target.sheet_sha256,
                                            "code_sha256": target.code_sha256}
                    continue
            if classification == "A" and worker != "local":
                if target.timeframe == "M1":
                    raise ScreenRefused("本批 A 類 M1 策略須由送篩者指定本機派工")
                if not a9_enabled:
                    raise ScreenRefused("A9 遠端派工尚未啟用；請先使用本機篩選")
                from .remote import assigned_host
                try:
                    remote_host = assigned_host(worker)
                except ValueError as exc:
                    raise ScreenRefused(str(exc)) from None
                if not remote_host.market_cache_only:
                    raise ScreenRefused("A9 只允許市場快取唯讀工作站；未建立家族預約")
            # Do not create/open the family ledger for a batch whose targets all
            # stop at pregate. Existing-row recovery still uses the ledger below.
            if ledger is None:
                ledger = LineageLedger(ledger_path)
            fingerprints = {"sheet_sha256": target.sheet_sha256, "code_sha256": target.code_sha256}
            version_id = f"{target.code}:v{target.version}"
            ledger.register_family(target.symbol, family_id, classification,
                                   metadata.get("family_source_evidence"),
                                   version_evidence=evidence,
                                   strategy_code=target.code, version_id=version_id,
                                   freeze_fingerprints=fingerprints)
            from .v2_upgrade import validate_registered_upgrade
            validate_registered_upgrade(target.dir, target.symbol, ledger_path=ledger_path)
            # Reservation identity is content-addressed so a new queue job can retry
            # the exact same frozen submission after a pre-scoring transport failure.
            # The transient job/request ID is stored separately for audit visibility.
            reservation_identity = {"snapshot_sha256": rules_submission["snapshot_sha256"],
                                    "symbol": target.symbol, "family_id": family_id,
                                    "version_id": version_id, "freeze_fingerprints": fingerprints}
            rid = hashlib.sha256(json.dumps(reservation_identity, sort_keys=True,
                                            separators=(",", ":")).encode("utf-8")).hexdigest()
            reservation = ledger.reserve_first_round(target.symbol, family_id, version_id, rid,
                                                     fingerprints, rules)
            targets.append(target)
            reservations[target.code] = reservation
            classifications[target.code] = classification
            family_ids[target.code] = family_id
        except (ScreenRefused, LineageError, OSError, ValueError, TypeError) as exc:
            refused[Path(d).name] = str(exc)
    strategies_dir = (Path(code_dirs[0]).parent if code_dirs
                      else config.ROOT / "strategies")

    def sync_validation_use(record: dict, target: Target) -> None:
        gates = record.get("gates", {}) or {}
        usage = (record.get("validation_use") or (gates.get("5") or {}).get("validation_use")
                 or (gates.get("A5") or {}).get("validation_use"))
        if not usage:
            return
        count = _log_uses(log, target)
        if count > 1:
            raise ScreenRefused(f"{target.code}：驗證使用記錄有重複行，拒絕繼續")
        if count == 0:
            _append_log(log, target, usage["range"], usage["passed"])
        validation_pending_path(log, target.code, target.sheet_sha256, target.code_sha256).unlink(missing_ok=True)

    if not targets:
        if not existing:
            result = {"records": {}, "refused": refused, "summary": None}
            if skipped:
                result["skipped"] = skipped
            return result
        for code, record in existing.items():
            sync_validation_use(record, existing_targets[code])
        recovery_inputs = {code: (Path(code_dirs[0]).parent / code, record) for code, record in existing.items()}
        recovered, summary = _finalize_v2_cohorts(recovery_inputs, rules=rules,
                                                   strategies_dir=strategies_dir, summary_path=summary_path)
        result = {"records": {**existing, **recovered}, "refused": refused, "summary": summary}
        if skipped:
            result["skipped"] = skipped
        return result
    # Mixed submissions can include an already-scored B record whose validation
    # result was persisted just before a crash but whose ledger row was not.
    for code, record in existing.items():
        sync_validation_use(record, existing_targets[code])
    pending_created = set()

    def authorize_validation(candidates):
        authorized = set()
        for target in candidates:
            if _log_uses(log, target):
                continue
            marker = validation_pending_path(log, target.code, target.sheet_sha256, target.code_sha256)
            if marker.exists():
                continue
            worker = os.environ.get("FX_SCREEN_WORKER", "local")
            if worker != "local":
                from .remote import preflight_validation
                vctx = class_ctx["A_validation"] if classifications[target.code] == "A" else class_ctx["B"]
                spec = _spec(vctx, target, "validate", target.defaults, "data", None, 0.0,
                             "驗證段", cacheable=False)
                preflight_validation(worker, [spec])
            if _mark_validation_pending(log, target):
                pending_created.add(target.code)
            else:
                continue
            authorized.add(target.code)
        return authorized

    try:
        out = runner(targets, ctx, ctx_by_class=class_ctx, config=rules["config"],
                     family_n={code: item.family_n for code, item in reservations.items()},
                     ruleset_snapshot=rules, classifications=classifications, family_ids=family_ids,
                     reservations=reservations, authorize_validation_fn=authorize_validation,
                     progress=ctx.progress)
    except BaseException as exc:
        _release_unstarted_markers(log, targets, pending_created, exc, ctx.progress)
        raise
    records = dict(existing)
    for code, (record, _) in out.items():
        reservation = reservations[code]
        record["ruleset_id"] = rules["ruleset_id"]
        record["rules_hash"] = rules["config_sha256"]
        record["submission_snapshot_sha256"] = rules_submission["snapshot_sha256"]
        record["submission_request_id"] = request_id
        record["family_id"] = reservation.family_id
        record["family_n"] = reservation.family_n
        if ledger is not None and isinstance(record.get("lineage"), dict):
            # 2026-12-08 裁定：參數全固定的原版若曾以九年整段評估看過驗證段，轉調參後的版本在記錄上標明，供日後判讀。
            exposure = ledger.validation_exposure(reservation.symbol, reservation.family_id)
            if exposure:
                record["lineage"]["prior_validation_exposure"] = exposure
        if code in legacy_qualifications:
            record["legacy_qualification_sha256"] = legacy_qualifications[code]
        batch = owner(code)
        if batch:
            _pending_score(record, batch, classifications[code])
        records[code] = record
        target = next(item for item in targets if item.code == code)
        # Persist the fully scored record before committing its validation-use row.
        # Same-version recovery can then repair the ledger without re-running gate 5.
        if batch:
            state_root = target.dir.parent.parent / ".cache"
            with batch_state.batch_lock(state_root, batch):
                if batch_state.cancellation_requested(state_root, batch):
                    batch_state.mark_cancelled(record, batch)
                write_record(target.dir, record)
        else:
            write_record(target.dir, record)
        sync_validation_use(record, target)
    requested_dirs = {Path(directory).name: Path(directory) for directory in code_dirs}
    write_inputs = {code: (requested_dirs[code], record) for code, record in records.items()
                    if code in requested_dirs}
    write_inputs.update({code: (Path(code_dirs[0]).parent / code, record)
                         for code, record in existing.items() if code not in write_inputs})
    cohort_records, summary = _finalize_v2_cohorts(write_inputs, rules=rules,
                                                   strategies_dir=strategies_dir, summary_path=summary_path)
    records.update(cohort_records)
    result = {"records": records, "refused": refused, "summary": summary}
    if skipped:
        result["skipped"] = skipped
    return result


def screen(code_dirs: list[Path], *, ctx: Ctx, rerun=False, validation_log=None, summary_path=None,
           tune_only: bool = False, expected_version: int | None = None,
           expected_fingerprint: tuple[str, str] | None = None,
           rules_submission: dict | None = None, request_id: str | None = None) -> dict:
    """Run and persist screening under cross-process locks per strategy.

    Lock codes in a consistent order for overlapping multi-strategy CLI runs.
    Separate short ledger locks let distinct strategies run independently.
    Tune-only runs never inspect or lock the validation ledger.
    """
    if rules_submission is None:
        rules_submission = submission_snapshot(cfg=getattr(ctx, "cfg", None),
                                               segments=getattr(ctx, "segments", None))
    rules_submission = validate_submission_snapshot(rules_submission)
    rules = rules_submission["rules"]
    if rules["mode"] == "v2":
        from .v2 import screen_v2

        if tune_only:
            raise ScreenRefused("v2 不提供舊制 --tune-only；請使用 v2 第一輪記錄")
        log_path = validation_log_path(validation_log).resolve()
        lock_dir = _validation_lock_dir(log_path)
        codes = sorted({Path(d).name for d in code_dirs})
        with ExitStack() as locks:
            locks.enter_context(_file_lock(lock_dir.with_suffix(".lock"), shared=True))
            for code in codes:
                key = hashlib.sha256(code.encode()).hexdigest()
                locks.enter_context(_file_lock(lock_dir / f"strategy-{key}.lock"))
            return _screen_v2_locked(code_dirs, ctx=ctx, rerun=rerun, validation_log=log_path,
                                     summary_path=summary_path, expected_version=expected_version,
                                     expected_fingerprint=expected_fingerprint, rules_submission=rules_submission,
                                     request_id=request_id, runner=screen_v2)
    if tune_only:
        return _screen_locked(code_dirs, ctx=ctx, rerun=rerun, validation_log=validation_log,
                              summary_path=summary_path, tune_only=True, expected_version=expected_version,
                              expected_fingerprint=expected_fingerprint, rules_submission=rules_submission)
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
                              expected_version=expected_version, expected_fingerprint=expected_fingerprint,
                              rules_submission=rules_submission)


# ── 輸出 ────────────────────────────────────────────────
STATUS_TEXT = {"pass": "通過", "fail": "不通過", "unchecked": "未查"}


def _f(x, d=2):
    return "—" if x is None else f"{x:+.{d}f}"


def render(rec: dict) -> str:
    if rec.get("ruleset_id") == "two_round_v2":
        lineage = rec.get("lineage") or {}
        cohort = rec.get("cohort") or rec.get("correlation") or {}
        if rec.get("first_round_passed"):
            label = "第一輪合格（目前候選）"
        elif rec.get("statistical_passed") and cohort.get("status") == "redundant":
            label = f"統計通過；{cohort.get('reason') or '相關性冗餘'}"
        elif rec.get("statistical_passed"):
            label = "統計門通過；候選待整組相關性裁定"
        else:
            label = "第一輪統計未合格"
        lines = [f"{rec['code']}（{rec['name']}，v{rec['version']}，{rec['symbol']} {rec['timeframe']}）：{label}",
                 f"  規則：兩輪制 v2 · {lineage.get('classification', '?')} 類 · 家族 {lineage.get('family_id', '?')} · N={lineage.get('family_n', '?')} · hash {rec.get('rules_hash', '')[:12]}"]
        for key, gate in rec.get("gates", {}).items():
            status = gate.get("status", "unchecked")
            note = gate.get("expectancy_pips")
            metric = f"；每筆期望 {_f(note)} 點" if note is not None else ""
            lines.append(f"  {key}：{status}{metric}")
        return "\n".join(lines)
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
