"""方案一：穩定度優先。只讀 strategies/<code>/篩選記錄.json 的調參段逐日損益，
用跨品種無量綱的月度指標排序，並以低相關貪心選取；附前向（walk-forward）對照檢驗。

純計算：不寫盤、不碰驗證段與保留段。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

TUNE_END_LIMIT = pd.Timestamp("2021-01-01")
MIN_ACTIVE_MONTHS = 12
MIN_OVERLAP = 12
SCORE_KEYS = ("positive_month_share", "positive_year_share", "monthly_sharpe",
              "worst_12m_z", "max_drawdown_z")
DROP_BEST_WEIGHT = 0.5
SAMPLE_SHRINK = 12          # 樣本折扣：有成交月份 n 的分數乘 n/(n+12)
WARN_TUNE_ONLY = "只用調參段 2015–2020；不含驗證段與保留段"
WARN_RESEARCH = "研究模式：含未通過第一輪的策略，僅供檢驗方法，不可據此上線"


@dataclass
class Candidate:
    code: str
    name: str
    symbol: str
    family_id: str | None
    first_round_passed: bool
    stopped_at: str | None
    monthly: pd.Series = field(repr=False)


# ---------------------------------------------------------------- 載入
def _naive(s) -> pd.Timestamp:
    t = pd.Timestamp(s)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t


def _monthly_from_series(cs: dict) -> pd.Series:
    """逐日損益 → 月末索引的月度損益和（整個窗口，無損益的月份補 0）。"""
    start, end = _naive(cs["start"]), _naive(cs["end_exclusive"])
    if end > TUNE_END_LIMIT:
        raise ValueError(f"series end_exclusive {end.date()} 超過 2021-01-01：驗證/保留段不得進入")
    daily = cs.get("daily")
    if not isinstance(daily, dict) or not daily:
        raise KeyError("daily 缺失或為空")
    days = pd.to_datetime(pd.Series(list(daily.keys())), utc=True).dt.tz_localize(None).dt.normalize()
    if (days >= TUNE_END_LIMIT).any():
        raise ValueError("series 含 2021-01-01 及之後的日期：驗證/保留段不得進入")
    vals = pd.Series([float(v) for v in daily.values()], index=pd.DatetimeIndex(days))
    if not np.isfinite(vals.to_numpy()).all():
        raise ValueError("series 含非有限數值")
    periods = pd.period_range(start.to_period("M"), (end - pd.Timedelta(days=1)).to_period("M"), freq="M")
    s = vals.groupby(vals.index.to_period("M")).sum().reindex(periods, fill_value=0.0)
    s.index = pd.DatetimeIndex([p.end_time.normalize() for p in periods])
    return s.astype(float)


def _scan_dir(root: Path) -> Path:
    root = Path(root)
    return root / "strategies" if (root / "strategies").is_dir() else root


def load_candidates(root: Path, include_failed: bool = False):
    """回傳 (candidates, skipped)。root 可為倉庫根或 strategies 目錄。
    遇到含 2021+ 資料的序列直接 raise ValueError。skipped = [{code, reason}]。"""
    base = _scan_dir(root)
    cands: list[Candidate] = []
    skipped: list[dict] = []
    for f in sorted(base.glob("*/篩選記錄.json")):
        code = f.parent.name
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            skipped.append({"code": code, "reason": f"記錄無法解析：{e}"})
            continue
        if not isinstance(d, dict):
            skipped.append({"code": code, "reason": "記錄格式不是物件"})
            continue
        passed = bool(d.get("first_round_passed"))
        if not passed and not include_failed:
            continue
        cs = d.get("correlation_series")
        if not isinstance(cs, dict):
            skipped.append({"code": code, "reason": "沒有 correlation_series"})
            continue
        try:
            monthly = _monthly_from_series(cs)
        except ValueError as e:
            raise ValueError(f"{code}: {e}") from e
        except Exception as e:  # noqa: BLE001
            skipped.append({"code": code, "reason": f"序列無效：{e}"})
            continue
        fam = d.get("family_id") or (d.get("lineage") or {}).get("family_id")
        cands.append(Candidate(code=d.get("code") or code, name=d.get("name") or "",
                               symbol=d.get("symbol") or "", family_id=fam,
                               first_round_passed=passed, stopped_at=d.get("stopped_at"),
                               monthly=monthly))
    return cands, skipped


# ---------------------------------------------------------------- 指標
def _cut(monthly: pd.Series, before) -> pd.Series:
    if before is None:
        return monthly
    return monthly[monthly.index < _naive(before)]


def _max_drawdown(m: pd.Series) -> float:
    cum = np.concatenate([[0.0], m.cumsum().to_numpy()])
    return float((cum - np.maximum.accumulate(cum)).min())


def metrics(monthly: pd.Series, *, before=None, min_active: int = MIN_ACTIVE_MONTHS) -> dict:
    """無量綱月度指標，只用索引 < before 的月份。"""
    m = _cut(monthly, before)
    nz = m != 0
    active = int(nz.sum())
    out: dict = {"months": int(len(m)), "active_months": active,
                 "insufficient": active < min_active}
    out["positive_month_share"] = float((m > 0).sum() / active) if active else None
    yearly = m.groupby(m.index.year).sum()
    year_active = (m != 0).groupby(m.index.year).any()
    yearly = yearly[year_active[yearly.index].to_numpy()]
    out["positive_year_share"] = float((yearly > 0).sum() / len(yearly)) if len(yearly) else None
    out["drop_best_year_positive"] = bool(len(yearly) > 0 and (m.sum() - yearly.max()) > 0)
    sd = float(m.std(ddof=1)) if len(m) > 1 else 0.0
    if not np.isfinite(sd) or sd <= 0:
        out.update(monthly_sharpe=None, worst_12m_z=None, max_drawdown_z=None)
        return out
    ann = sd * math.sqrt(12)
    out["monthly_sharpe"] = float(m.mean() / sd * math.sqrt(12))
    out["worst_12m_z"] = float(m.rolling(12).sum().min() / ann) if len(m) >= 12 else None
    out["max_drawdown_z"] = _max_drawdown(m) / ann
    return out


def _pct_rank(values: list) -> list:
    """百分位名次：最小=0、最大=1，並列取平均名次；None 記 0；只有 1 個樣本記 1。"""
    n = len(values)
    if n == 1:
        return [1.0]
    s = pd.Series([(-np.inf if v is None else v) for v in values], dtype=float)
    r = s.rank(method="average")
    return [float((x - 1) / (n - 1)) for x in r]


def stability_score(mlist: list[dict]) -> list:
    """穩定度分數（0~1，越高越穩）。
    在「樣本充足」的候選之間，對 positive_month_share、positive_year_share、monthly_sharpe、
    worst_12m_z、max_drawdown_z 各取百分位名次（越大越好；回撤越不負越好）；
    drop_best_year_positive 以 0/1 計，權重 0.5。
    score = (五項名次之和 + 0.5 * drop_best) / 5.5 × 樣本折扣 n/(n+SAMPLE_SHRINK)，n = 有成交的月份數
    （少月份的策略靠百分位名次也能衝高分，折扣把它往下拉）。樣本不足 -> None。"""
    idx = [i for i, m in enumerate(mlist) if not m.get("insufficient")]
    out: list = [None] * len(mlist)
    if not idx:
        return out
    ranks = {k: _pct_rank([mlist[i].get(k) for i in idx]) for k in SCORE_KEYS}
    for j, i in enumerate(idx):
        tot = sum(ranks[k][j] for k in SCORE_KEYS)
        tot += DROP_BEST_WEIGHT * (1.0 if mlist[i].get("drop_best_year_positive") else 0.0)
        n = mlist[i].get("active_months") or 0
        out[i] = tot / (len(SCORE_KEYS) + DROP_BEST_WEIGHT) * (n / (n + SAMPLE_SHRINK))
    return out


# ---------------------------------------------------------------- 相關
def correlation_matrix(cands: list[Candidate], before=None) -> pd.DataFrame:
    cols = {c.code: _cut(c.monthly, before) for c in cands}
    df = pd.DataFrame(cols)
    n = len(cands)
    mat = np.full((n, n), np.nan)
    codes = [c.code for c in cands]
    for i in range(n):
        for j in range(n):
            a, b = df.iloc[:, i].dropna(), df.iloc[:, j].dropna()
            idx = a.index.intersection(b.index)
            a, b = a[idx], b[idx]
            if int(((a != 0) & (b != 0)).sum()) < MIN_OVERLAP or len(idx) < 2:
                continue
            if a.std(ddof=1) == 0 or b.std(ddof=1) == 0:
                continue
            mat[i, j] = float(np.corrcoef(a.to_numpy(), b.to_numpy())[0, 1])
    return pd.DataFrame(mat, index=codes, columns=codes)


# ---------------------------------------------------------------- 排序
def rank(cands: list[Candidate], before=None, k: int | None = None) -> list[dict]:
    ml = [metrics(c.monthly, before=before) for c in cands]
    sc = stability_score(ml)
    elig = [i for i in range(len(cands)) if sc[i] is not None]
    by_stab = sorted(elig, key=lambda i: (-sc[i], cands[i].code))
    stab_pos = {i: n + 1 for n, i in enumerate(by_stab)}
    corr = correlation_matrix([cands[i] for i in elig], before=before) if elig else None
    code_of = {i: cands[i].code for i in elig}

    def cval(i, j):
        v = corr.loc[code_of[i], code_of[j]]
        return 0.0 if pd.isna(v) else float(v)

    picked: list[int] = []
    rows: list[dict] = []
    remaining = list(by_stab)
    limit = len(elig) if k is None else min(k, len(elig))
    while remaining and len(picked) < limit:
        best, best_adj, best_mc, best_with = None, -np.inf, None, None
        for i in remaining:
            if picked:
                mc, w = max(((cval(i, p), p) for p in picked), key=lambda t: t[0])
            else:
                mc, w = None, None
            adj = sc[i] * (1 - max(0.0, mc)) if mc is not None else sc[i]
            if adj > best_adj + 1e-12:
                best, best_adj, best_mc, best_with = i, adj, mc, w
        i = best
        remaining.remove(i)
        if best_mc is not None and best_mc > 0.3 and best_adj < sc[i] - 1e-9:
            reason = f"與 {cands[best_with].code} 相關 {best_mc:.2f}，排序下調"
        else:
            reason = f"穩定度第 {stab_pos[i]}"
        picked.append(i)
        rows.append({"rank": len(picked), "code": cands[i].code, "name": cands[i].name,
                     "symbol": cands[i].symbol, "score": sc[i], "adjusted_score": best_adj,
                     "max_corr_with_picked": best_mc,
                     "most_correlated_with": cands[best_with].code if best_with is not None else None,
                     "metrics": ml[i], "reason": reason})
    if k is None:
        for i in range(len(cands)):
            if sc[i] is None:
                rows.append({"rank": None, "code": cands[i].code, "name": cands[i].name,
                             "symbol": cands[i].symbol, "score": None, "adjusted_score": None,
                             "max_corr_with_picked": None, "most_correlated_with": None,
                             "metrics": ml[i],
                             "reason": f"有效月份 {ml[i]['active_months']} < {MIN_ACTIVE_MONTHS}，樣本不足"})
    return rows


# ---------------------------------------------------------------- 前向檢驗
def _port_stats(mat: np.ndarray) -> tuple[float, float]:
    """mat: 月數 x 策略數（已風險標準化）；等權組合。"""
    p = mat.mean(axis=1)
    return float(p.mean()), float((p > 0).mean())


def walk_forward(cands: list[Candidate], *, years=(2017, 2018, 2019, 2020), k: int = 3,
                 random_draws: int = 1000, seed: int = 0) -> dict:
    years = list(years)
    by_code = {c.code: c for c in cands}
    per_year: dict = {}
    elig_by_year: dict = {}
    norm: dict = {}
    for y in years:
        before = pd.Timestamp(year=y, month=1, day=1)
        ml = [metrics(c.monthly, before=before) for c in cands]
        elig, sds = [], {}
        for c, m in zip(cands, ml):
            ins = _cut(c.monthly, before)
            sd = float(ins.std(ddof=1)) if len(ins) > 1 else 0.0
            if not m["insufficient"] and np.isfinite(sd) and sd > 0:
                elig.append(c)
                sds[c.code] = sd
        if len(elig) < k + 1:
            return {"ok": False, "reason": f"{y} 年初可用候選 {len(elig)} 個，少於 k+1={k + 1}"}
        test = {c.code: c.monthly[(c.monthly.index >= pd.Timestamp(year=y, month=1, day=1)) &
                                  (c.monthly.index < pd.Timestamp(year=y + 1, month=1, day=1))]
                for c in elig}
        if any(len(v) == 0 for v in test.values()):
            return {"ok": False, "reason": f"{y} 年沒有測試數據"}
        norm[y] = pd.DataFrame({code: v / sds[code] for code, v in test.items()})
        elig_by_year[y] = elig

    fixed_codes = [r["code"] for r in rank(elig_by_year[years[0]],
                                           before=pd.Timestamp(year=years[0], month=1, day=1), k=k)]
    rng = np.random.default_rng(seed)
    methods = {m: {} for m in ("top_k", "fixed", "equal_all", "random_k")}
    for y in years:
        df = norm[y]
        before = pd.Timestamp(year=y, month=1, day=1)
        top = [r["code"] for r in rank(elig_by_year[y], before=before, k=k)]
        mr, ps = _port_stats(df[top].to_numpy())
        methods["top_k"][y] = {"codes": top, "mean_return": mr, "positive_month_share": ps}
        fx = [c for c in fixed_codes if c in df.columns]
        if fx:
            mr, ps = _port_stats(df[fx].to_numpy())
            methods["fixed"][y] = {"codes": fx, "mean_return": mr, "positive_month_share": ps}
        else:
            methods["fixed"][y] = {"codes": [], "mean_return": None, "positive_month_share": None}
        mr, ps = _port_stats(df.to_numpy())
        methods["equal_all"][y] = {"n": df.shape[1], "mean_return": mr, "positive_month_share": ps}
        arr = df.to_numpy()
        mrs, pss = [], []
        for _ in range(random_draws):
            pick = rng.choice(arr.shape[1], size=k, replace=False)
            a, b = _port_stats(arr[:, pick])
            mrs.append(a)
            pss.append(b)
        mrs = np.array(mrs)
        methods["random_k"][y] = {
            "mean_return": float(mrs.mean()), "median_return": float(np.median(mrs)),
            "p5_return": float(np.percentile(mrs, 5)), "p95_return": float(np.percentile(mrs, 95)),
            "positive_month_share": float(np.mean(pss))}

    def avg(m, key):
        v = [methods[m][y][key] for y in years if methods[m][y].get(key) is not None]
        return float(np.mean(v)) if v else None

    summary = {m: {"mean_return": avg(m, "mean_return"),
                   "positive_month_share": avg(m, "positive_month_share")} for m in methods}
    beat_eq = sum(methods["top_k"][y]["mean_return"] > methods["equal_all"][y]["mean_return"] for y in years)
    beat_rd = sum(methods["top_k"][y]["mean_return"] > methods["random_k"][y]["median_return"] for y in years)
    n = len(years)
    summary["top_k_beats_equal_all_years"] = int(beat_eq)
    summary["top_k_beats_random_median_years"] = int(beat_rd)
    if beat_eq * 2 > n and beat_rd * 2 > n:
        verdict = f"穩定度排序在 {n} 個測試年中 {beat_eq} 年勝過全體等權、{beat_rd} 年勝過隨機中位數：有一定前向價值"
    elif beat_eq * 2 <= n and beat_rd * 2 <= n:
        verdict = f"穩定度排序僅 {beat_eq}/{n} 年勝過全體等權、{beat_rd}/{n} 年勝過隨機中位數：看不出前向價值"
    else:
        verdict = f"結果不一致：勝全體等權 {beat_eq}/{n} 年、勝隨機中位數 {beat_rd}/{n} 年，證據不足"
    return {"ok": True, "years": years, "k": k, "random_draws": random_draws, "seed": seed,
            "fixed_codes": fixed_codes, "methods": {m: {str(y): v for y, v in d.items()}
                                                     for m, d in methods.items()},
            "summary": summary, "verdict": verdict}


# ---------------------------------------------------------------- 報告
def _clean(o):
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        return None if not math.isfinite(float(o)) else float(o)
    return o


def report(root, include_failed: bool = False, k: int = 3) -> dict:
    cands, skipped = load_candidates(root, include_failed=include_failed)
    warnings = [WARN_TUNE_ONLY]
    if include_failed:
        warnings.append(WARN_RESEARCH)
    rows = rank(cands) if cands else []
    cm = correlation_matrix(cands) if cands else pd.DataFrame()
    wf = walk_forward(cands, k=k) if cands else {"ok": False, "reason": "沒有候選"}
    if include_failed and wf.get("verdict"):
        wf["verdict"] += "（這批候選含未通過篩選的策略，比較基準本身偏弱，只說明排序方法可用，不代表可上線）"
    out = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "pool": "all_screened_research" if include_failed else "first_round_passed",
           "warnings": warnings, "candidates": len(cands), "skipped": skipped,
           "ranking": rows,
           "correlation": {"codes": list(cm.index),
                           "matrix": cm.where(cm.notna(), None).values.tolist()},
           "walk_forward": wf}
    return _clean(out)


# ---------------------------------------------------------------- CLI 文字輸出
def render(rep: dict) -> str:
    L = []
    for w in rep["warnings"]:
        L.append(f"警告：{w}")
    L.append(f"候選 {rep['candidates']} 個；略過 {len(rep['skipped'])} 個")
    L.append("")
    L.append(f"{'名次':>4}  {'策略':<30} {'品種':<7} {'穩定度':>7} {'調整後':>7} {'最大相關':>8} {'有效月':>6}  說明")

    def f(v, d=3):
        return "-" if v is None else f"{v:.{d}f}"
    for r in rep["ranking"]:
        L.append(f"{(r['rank'] or '-')!s:>4}  {r['code']:<30} {r['symbol']:<7} {f(r['score']):>7} "
                 f"{f(r['adjusted_score']):>7} {f(r['max_corr_with_picked'], 2):>8} "
                 f"{r['metrics']['active_months']:>6}  {r['reason']}")
    wf = rep["walk_forward"]
    L.append("")
    if not wf.get("ok"):
        L.append(f"前向檢驗：未執行（{wf.get('reason')}）")
    else:
        L.append(f"前向檢驗（k={wf['k']}，測試年 {wf['years']}；風險標準化月均報酬 / 組合正月份占比）")
        names = {"top_k": "逐年重選前k", "fixed": "固定前k", "equal_all": "全體等權", "random_k": "隨機k均值"}
        for m, label in names.items():
            s = wf["summary"][m]
            L.append(f"  {label:<10} 月均 {f(s['mean_return'])}  正月份 {f(s['positive_month_share'], 2)}")
        L.append(f"結論：{wf['verdict']}")
    return "\n".join(L)
