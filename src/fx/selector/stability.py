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

TUNE_START_LIMIT = pd.Timestamp("2015-01-01")
TUNE_END_LIMIT = pd.Timestamp("2021-01-01")
MIN_ACTIVE_MONTHS = 12
MIN_OVERLAP = 12
SCORE_KEYS = ("positive_month_share", "positive_year_share", "monthly_sharpe",
              "worst_12m_z", "max_drawdown_z")
DROP_BEST_WEIGHT = 0.5
SAMPLE_SHRINK = 12          # 樣本折扣：有成交月份 n 的分數乘 n/(n+12)
WARN_TUNE_ONLY = ("僅使用 2015–2020 調參段。候選池由事後留存的篩選記錄組成，"
                  "可能有選樣偏差，前向比較僅供研究。")
WARN_RESEARCH = "研究模式包含未通過第一輪的策略，僅供比較這批候選的排序表現。"


@dataclass
class Candidate:
    code: str
    name: str
    symbol: str
    family_id: str | None
    first_round_passed: bool
    stopped_at: str | None
    monthly: pd.Series = field(repr=False)
    version: int | str | None = None


# ---------------------------------------------------------------- 載入
def _naive(s) -> pd.Timestamp:
    t = pd.Timestamp(s)
    if pd.isna(t):
        raise ValueError("日期缺失或無效")
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t


def _monthly_from_series(cs: dict, tune_range=None) -> pd.Series:
    """只匯總宣告區間完整覆蓋、有日記錄的月曆月。實際記錄的零損益也保留。"""
    start, end = _naive(cs["start"]), _naive(cs["end_exclusive"])
    if not TUNE_START_LIMIT <= start < end <= TUNE_END_LIMIT:
        raise ValueError("序列起迄須在調參段 [2015-01-01, 2021-01-01) 內")
    if tune_range is not None:
        if (not isinstance(tune_range, (list, tuple)) or len(tune_range) != 2
                or not _naive(tune_range[0]) <= start < end <= _naive(tune_range[1])):
            raise ValueError("序列起迄超出記錄聲明的調參段 ranges.tune")
    daily = cs.get("daily")
    if not isinstance(daily, dict) or not daily:
        raise KeyError("daily 缺失或為空")
    days = pd.to_datetime(list(daily), format="ISO8601", utc=True).tz_localize(None)
    if days.hasnans or days.min() < start or days.max() >= end:
        raise ValueError("日資料日期缺失或超出序列聲明的 [start, end_exclusive)")
    days = days.normalize()
    if days.has_duplicates:
        raise ValueError("日資料含重複的 UTC 日期")
    vals = pd.Series(list(daily.values()), index=days, dtype=float)
    if not np.isfinite(vals.to_numpy()).all():
        raise ValueError("日資料含非有限數值")
    with np.errstate(over="ignore", invalid="ignore"):
        sums = vals.groupby(days.to_period("M")).sum()
    if not np.isfinite(sums.to_numpy()).all():
        raise ValueError("月度損益合計含非有限數值")
    periods = pd.period_range(start.to_period("M"), end.to_period("M") - 1, freq="M")
    # 缺整月的欄位保留為 NaN，讓排名和前向檢驗均能區分資料缺失與真的零損益。
    monthly = sums.reindex(periods[periods.start_time >= start])
    monthly.index = monthly.index.to_timestamp(how="end").normalize()
    return monthly


def _scan_dir(root: Path) -> Path:
    root = Path(root)
    return root / "strategies" if (root / "strategies").is_dir() else root


def _load_pool(root: Path, include_failed: bool, symbol: str | None):
    base = _scan_dir(root)
    cands: list[Candidate] = []
    skipped: list[dict] = []
    counts: dict[str, int] = {}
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
        raw_symbol = d.get("symbol")
        record_symbol = raw_symbol.strip().upper() if isinstance(raw_symbol, str) else ""
        if record_symbol:
            counts.setdefault(record_symbol, 0)
        selected = symbol is None or symbol == record_symbol
        passed = d.get("first_round_passed")
        reason = None
        if not isinstance(passed, bool):
            reason = "first_round_passed 必須是布林值"
        elif d.get("code") != code:
            reason = "記錄的策略代號與資料夾名稱不符"
        elif not record_symbol:
            reason = "缺少品種"
        if reason:
            if selected:
                skipped.append({"code": code, "reason": reason})
            continue
        if not passed and not include_failed:
            continue
        cs = d.get("correlation_series")
        try:
            if not isinstance(cs, dict):
                raise KeyError("沒有 correlation_series")
            ranges = d.get("ranges")
            if "ranges" in d and (not isinstance(ranges, dict) or ranges.get("tune") is None):
                raise ValueError("記錄缺少已聲明的調參段 ranges.tune")
            monthly = _monthly_from_series(cs, ranges["tune"] if ranges else None)
        except ValueError as e:
            if selected:
                raise ValueError(f"{code}: {e}") from e
            continue
        except (KeyError, TypeError, OverflowError) as e:
            if selected:
                skipped.append({"code": code, "reason": f"序列無效：{e}"})
            continue
        counts[record_symbol] += 1
        if not selected:
            continue
        lineage = d.get("lineage")
        fam = d.get("family_id") or (lineage.get("family_id") if isinstance(lineage, dict) else None)
        cands.append(Candidate(code=code, name=d.get("name") or "",
                               symbol=record_symbol, family_id=fam, version=d.get("version"),
                               first_round_passed=passed, stopped_at=d.get("stopped_at"),
                               monthly=monthly))
    return cands, skipped, dict(sorted(counts.items()))


def load_candidates(root: Path, include_failed: bool = False):
    """回傳 (candidates, skipped)。root 可為倉庫根或 strategies 目錄。"""
    cands, skipped, _ = _load_pool(root, include_failed, symbol=None)
    return cands, skipped


# ---------------------------------------------------------------- 指標
def _cut(monthly: pd.Series, before) -> pd.Series:
    if monthly.index.tz is not None:
        monthly = monthly.tz_convert(None)
    if before is None:
        return monthly
    return monthly[monthly.index < _naive(before)]


def _max_drawdown(m: pd.Series) -> float:
    cum = np.concatenate([[0.0], m.cumsum().to_numpy()])
    return float((cum - np.maximum.accumulate(cum)).min())


def _missing_months(m: pd.Series) -> int:
    if m.empty:
        return 0
    first, last = m.index[0].to_period("M"), m.index[-1].to_period("M")
    return last.ordinal - first.ordinal + 1 - int(m.count())


def metrics(monthly: pd.Series, *, before=None, min_active: int = MIN_ACTIVE_MONTHS) -> dict:
    """無量綱月度指標，只用索引 < before 的月份。"""
    m = _cut(monthly, before)
    nz = m.notna() & m.ne(0)
    active = int(nz.sum())
    missing = _missing_months(m)
    out: dict = {"months": int(len(m)), "active_months": active, "missing_months": missing,
                 "insufficient": bool(missing) or active < min_active}
    if missing:
        out.update(dict.fromkeys(SCORE_KEYS), drop_best_year_positive=None)
        return out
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
    df = pd.DataFrame({c.code: _cut(c.monthly, before) for c in cands})
    # Pearson 用兩者皆有記錄的所有月份。僅重疊門檻另外計算兩者同時非零的月數。
    active = (df.notna() & df.ne(0)).to_numpy(dtype=np.int64)
    overlap = active.T @ active
    return df.corr(method="pearson").clip(-1, 1).where(overlap >= MIN_OVERLAP)


# ---------------------------------------------------------------- 排序
def rank(cands: list[Candidate], before=None, k: int | None = None) -> list[dict]:
    ml = [metrics(c.monthly, before=before) for c in cands]
    sc = stability_score(ml)
    elig = [i for i in range(len(cands)) if sc[i] is not None]
    by_stab = sorted(elig, key=lambda i: (-sc[i], cands[i].code))
    stab_pos = {i: n + 1 for n, i in enumerate(by_stab)}
    corr = correlation_matrix([cands[i] for i in elig], before=before).fillna(0.0).to_numpy()
    pos = {i: j for j, i in enumerate(elig)}
    # 每取一個成員，更新其餘候選與已取成員的最大相關；同值保留先取的成員。
    max_corr: dict[int, float] = {}
    corr_with: dict[int, int] = {}

    picked: list[int] = []
    rows: list[dict] = []
    remaining = list(by_stab)
    limit = len(elig) if k is None else min(k, len(elig))
    while remaining and len(picked) < limit:
        best, best_adj, best_mc, best_with = None, -np.inf, None, None
        for i in remaining:
            mc = max_corr.get(i)
            adj = sc[i] * (1 - max(0.0, mc)) if mc is not None else sc[i]
            if adj > best_adj + 1e-12:
                best, best_adj, best_mc, best_with = i, adj, mc, corr_with.get(i)
        i = best
        remaining.remove(i)
        if best_mc is not None and best_mc > 0.3 and best_adj < sc[i] - 1e-9:
            reason = f"與 {cands[best_with].code} 相關 {best_mc:.2f}，排序下調"
        else:
            reason = f"穩定度第 {stab_pos[i]}"
        picked.append(i)
        rows.append({"rank": len(picked), "code": cands[i].code, "name": cands[i].name,
                     "symbol": cands[i].symbol, "version": cands[i].version,
                     "score": sc[i], "adjusted_score": best_adj,
                     "max_corr_with_picked": best_mc,
                     "most_correlated_with": cands[best_with].code if best_with is not None else None,
                     "metrics": ml[i], "reason": reason})
        for j in remaining:
            value = float(corr[pos[j], pos[i]])
            if j not in max_corr or value > max_corr[j]:
                max_corr[j], corr_with[j] = value, i
    if k is None:
        for i in range(len(cands)):
            if sc[i] is None:
                missing = ml[i]["missing_months"]
                reason = (f"缺少 {missing} 個月的日記錄，無法評分" if missing else
                          f"有效月份 {ml[i]['active_months']} < {MIN_ACTIVE_MONTHS}，樣本不足")
                rows.append({"rank": None, "code": cands[i].code, "name": cands[i].name,
                             "symbol": cands[i].symbol, "version": cands[i].version,
                             "score": None, "adjusted_score": None,
                             "max_corr_with_picked": None, "most_correlated_with": None,
                             "metrics": ml[i], "reason": reason})
    return rows


# ---------------------------------------------------------------- 前向檢驗
def _port_stats(mat: np.ndarray) -> tuple[float, float]:
    """mat: 月數 x 策略數（已風險標準化）；等權組合。"""
    p = mat.mean(axis=1)
    return float(p.mean()), float((p > 0).mean())


def walk_forward(cands: list[Candidate], *, years=(2017, 2018, 2019, 2020), k: int = 3,
                 random_draws: int = 1000, seed: int = 0) -> dict:
    years = list(years)
    if (not years or any(not isinstance(y, (int, np.integer))
                         or not TUNE_START_LIMIT.year <= y < TUNE_END_LIMIT.year for y in years)
            or years != sorted(set(years))):
        return {"ok": False, "reason": "測試年度須在 2015–2020 之間，且依時間遞增"}
    for value, label in ((k, "k"), (random_draws, "隨機抽樣次數")):
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or value < 1:
            return {"ok": False, "reason": f"{label} 必須是正整數"}

    monthlies = {}
    for c in cands:
        if c.code in monthlies:
            return {"ok": False, "reason": f"策略代號 {c.code} 重複"}
        if not isinstance(c.monthly.index, pd.DatetimeIndex):
            return {"ok": False, "reason": f"{c.code} 的月資料缺少日期索引"}
        monthly = _cut(c.monthly, None)
        dates = monthly.index
        if (dates.hasnans or dates.has_duplicates or not dates.is_monotonic_increasing
                or not dates.is_month_end.all() or not dates.equals(dates.normalize())):
            return {"ok": False, "reason": f"{c.code} 的月資料須按 UTC 月末排序，每月一筆"}
        if (dates < TUNE_START_LIMIT).any() or (dates >= TUNE_END_LIMIT).any():
            return {"ok": False, "reason": f"{c.code} 的月資料超出 2015–2020 調參段"}
        monthlies[c.code] = monthly

    fixed_codes = []
    rng = np.random.default_rng(seed)
    methods = {m: {} for m in ("top_k", "fixed", "equal_all", "random_k")}
    for y in years:
        before = pd.Timestamp(year=y, month=1, day=1)
        elig, sds = [], {}
        for c in cands:
            ins = _cut(monthlies[c.code], before)
            if _missing_months(ins) or not np.isfinite(ins.to_numpy()).all():
                return {"ok": False, "reason": f"{y} 年初 {c.code} 的歷史月資料有缺月或非有限數值"}
            sd = float(ins.std(ddof=1)) if len(ins) > 1 else 0.0
            if not np.isfinite(sd):
                return {"ok": False, "reason": f"{y} 年初 {c.code} 的歷史月標準差非有限值"}
            if (ins != 0).sum() >= MIN_ACTIVE_MONTHS and sd > 0:
                elig.append(c)
                sds[c.code] = sd
        missing = [code for code in fixed_codes if code not in sds]
        if missing:
            return {"ok": False, "reason": f"{y} 年固定前 {k} 名缺少可比較成員 {', '.join(missing)}"}
        if len(elig) < k + 1:
            return {"ok": False, "reason": f"{y} 年初可用候選 {len(elig)} 個，少於 k+1={k + 1}"}
        top = [r["code"] for r in rank(elig, before=before, k=k)]
        if len(top) != k:
            return {"ok": False, "reason": f"{y} 年初無法選足 {k} 個成員"}
        if not fixed_codes:
            fixed_codes = list(top)

        # 先在年初定下成員與風險尺度。任一當年可用者缺月，就無法共同驗收四種方法。
        calendar = pd.date_range(before, periods=12, freq="ME")
        test = {}
        for code, sd in sds.items():
            monthly = monthlies[code]
            values = monthly[monthly.index.year == y]
            if not values.index.equals(calendar) or not np.isfinite(values.to_numpy()).all():
                return {"ok": False, "reason": f"{y} 年 {code} 需要完整 12 個月曆月，且各月損益須為有限數值"}
            test[code] = values / sd
        df = pd.DataFrame(test, index=calendar)
        arr = df.to_numpy()
        if not np.isfinite(arr).all():
            return {"ok": False, "reason": f"{y} 年風險標準化月損益含非有限數值"}

        mr, ps = _port_stats(df[top].to_numpy())
        methods["top_k"][y] = {"codes": top, "mean_return": mr, "positive_month_share": ps}
        mr, ps = _port_stats(df[fixed_codes].to_numpy())
        methods["fixed"][y] = {"codes": list(fixed_codes), "mean_return": mr, "positive_month_share": ps}
        mr, ps = _port_stats(arr)
        methods["equal_all"][y] = {"n": df.shape[1], "mean_return": mr, "positive_month_share": ps}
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
        if any(not math.isfinite(v) for rows in methods.values()
               for key, v in rows[y].items() if key != "codes"):
            return {"ok": False, "reason": f"{y} 年組合統計含非有限數值"}

    def avg(m, key):
        return float(np.mean([methods[m][y][key] for y in years]))

    summary = {m: {"mean_return": avg(m, "mean_return"),
                   "positive_month_share": avg(m, "positive_month_share")} for m in methods}
    summary["random_k"]["median_return"] = avg("random_k", "median_return")
    if any(not math.isfinite(v) for row in summary.values() for v in row.values()):
        return {"ok": False, "reason": "跨年平均含非有限數值"}

    def wins(method, key="mean_return"):
        return sum(methods["top_k"][y]["mean_return"] > methods[method][y][key] for y in years)

    beat_fixed, beat_eq, beat_rd = wins("fixed"), wins("equal_all"), wins("random_k", "median_return")
    n = len(years)
    summary["top_k_beats_fixed_years"] = int(beat_fixed)
    summary["top_k_beats_equal_all_years"] = int(beat_eq)
    summary["top_k_beats_random_median_years"] = int(beat_rd)
    verdict = (f"按風險標準化月均損益，逐年重選勝固定前 {k} 名 {beat_fixed}/{n} 年、"
               f"勝全體等權 {beat_eq}/{n} 年、勝隨機中位數 {beat_rd}/{n} 年。"
               "固定組與重選組首年持有相同成員，平手計零勝。")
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


def report(root, include_failed: bool = False, k: int = 3, *, symbol: str | None = None) -> dict:
    """symbol 缺省時跨品種比較。symbol_counts 是套用候選池條件後、選品種前的筆數。"""
    symbol = symbol.strip().upper() if symbol is not None else None
    cands, skipped, counts = _load_pool(root, include_failed, symbol)
    warnings = [WARN_TUNE_ONLY]
    if include_failed:
        warnings.append(WARN_RESEARCH)
    rows = rank(cands) if cands else []
    cm = correlation_matrix(cands) if cands else pd.DataFrame()
    wf = walk_forward(cands, k=k) if cands else {"ok": False, "reason": "沒有候選"}
    out = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "pool": "all_screened_research" if include_failed else "first_round_passed",
           "symbol": symbol, "symbols": list(counts), "symbol_counts": counts,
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
    L.append(f"品種 {rep.get('symbol') or '全部品種合併'}，候選 {rep['candidates']} 個，略過 {len(rep['skipped'])} 個")
    if rep.get("symbol_counts"):
        counts = "、".join(f"{s} {n} 個" for s, n in rep["symbol_counts"].items())
        L.append(f"目前候選池各品種筆數為 {counts}")
    L.append("")
    L.append(f"{'名次':>4}  {'策略':<30} {'記錄版本':>5} {'品種':<7} {'穩定度':>7} "
             f"{'調整後':>7} {'最大相關':>8} {'有效月':>6}  說明")

    def f(v, d=3):
        return "-" if v is None else f"{v:.{d}f}"
    for r in rep["ranking"]:
        version = r.get("version") if r.get("version") is not None else "-"
        L.append(f"{(r['rank'] or '-')!s:>4}  {r['code']:<30} {version!s:>5} {r['symbol']:<7} {f(r['score']):>7} "
                 f"{f(r['adjusted_score']):>7} {f(r['max_corr_with_picked'], 2):>8} "
                 f"{r['metrics']['active_months']:>6}  {r['reason']}")
    wf = rep["walk_forward"]
    L.append("")
    if not wf.get("ok"):
        L.append(f"前向檢驗：未執行（{wf.get('reason')}）")
    else:
        L.append(f"前向檢驗（k={wf['k']}，損益以各策略年初的歷史月標準差為單位）")
        L.append("年度    逐年重選    固定前 k    全體等權    隨機平均    隨機中位數")
        for year in wf["years"]:
            y = str(year)
            values = [wf["methods"][m][y]["mean_return"] for m in ("top_k", "fixed", "equal_all", "random_k")]
            values.append(wf["methods"]["random_k"][y]["median_return"])
            L.append(f"{year}  " + "  ".join(f"{f(v):>10}" for v in values))
        L.append("跨年平均")
        names = {"top_k": "逐年重選前 k", "fixed": "固定前 k", "equal_all": "全體等權", "random_k": "隨機 k 平均"}
        for m, label in names.items():
            s = wf["summary"][m]
            L.append(f"  {label:<10} 月均 {f(s['mean_return'])}  正月份 {f(s['positive_month_share'], 2)}")
        median = wf["summary"]["random_k"].get("median_return")
        if median is not None:
            L.append(f"  隨機 k 的年度中位數平均 {f(median)}")
        L.append(f"結論：{wf['verdict']}")
    return "\n".join(L)
