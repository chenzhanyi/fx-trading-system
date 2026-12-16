"""數據質量報告：按品種 × 年統計，輸出 markdown 與 json。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import store

NY = "America/New_York"
_DAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _mow(s: str) -> int:
    """'Fri 17:00' → 一週中的分鐘數（週一 00:00 = 0）。"""
    d, hm = s.split()
    return _DAYS[d] * 1440 + _hm(hm)


def open_mask(times: pd.DatetimeIndex, session: dict) -> np.ndarray:
    """給定 UTC 時刻是否在交易時段內（按紐約時間的週開收市與日內休市）。"""
    ny = times.tz_convert(NY)
    mod = ny.hour * 60 + ny.minute
    mow = ny.day_of_week * 1440 + mod
    close_, open_ = _mow(session["week_close"]), _mow(session["week_open"])
    if close_ < open_:
        closed = (mow >= close_) & (mow < open_)
    else:
        closed = (mow >= close_) | (mow < open_)
    brk = session.get("daily_break")
    if brk:
        a, b = _hm(brk[0]), _hm(brk[1])
        closed |= (mod >= a) & (mod < b)
    return ~np.asarray(closed)


def count_gaps(times: pd.Series, session: dict, gap_minutes: int,
               start=None, end=None, *, issues: list | None = None) -> tuple[int, int]:
    """交易時段內連續缺失超過 gap_minutes 分鐘的段數，以及最長一段的分鐘數。"""
    if len(times) == 0:
        return 0, 0
    t = pd.DatetimeIndex(times).floor("min")
    start = start if start is not None else t.min()
    end = end if end is not None else t.max()
    grid = pd.date_range(start, end, freq="1min")
    missing = open_mask(grid, session) & ~grid.isin(t)
    if not missing.any():
        return 0, 0
    m = missing.astype(np.int8)
    edges = np.diff(np.concatenate([[0], m, [0]]))
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
    lengths = ends - starts
    significant = lengths > gap_minutes
    if issues is not None:
        for a, b in zip(starts[significant], ends[significant]):
            issues.append({"kind": "gap", "start": grid[a].isoformat(), "end": grid[b - 1].isoformat()})
    return int(significant.sum()), int(lengths.max())


def _record_ranges(issues: list, kind: str, times: pd.Series) -> None:
    """只記錄異常的首末分鐘（含端點），連續分鐘合併，不輸出價格。"""
    if times.empty:
        return
    t = pd.DatetimeIndex(times).floor("min").unique().sort_values()
    cuts = np.flatnonzero(t[1:] - t[:-1] > pd.Timedelta(minutes=1)) + 1
    for a, b in zip(np.r_[0, cuts], np.r_[cuts, len(t)]):
        issues.append({"kind": kind, "start": t[a].isoformat(), "end": t[b - 1].isoformat()})


def year_stats(df: pd.DataFrame, spec: dict, gap_minutes: int, start=None, end=None,
               *, issues: list | None = None) -> dict:
    """start/end：缺口網格的範圍（含端點）。不給就退回當年首根到末根（舊口徑）。"""
    t = df["time"]
    pip = spec["pip_size"]
    spread = (df["ask_close"] - df["bid_close"]) / pip
    gaps, longest = count_gaps(t, spec["session"], gap_minutes, start=start, end=end, issues=issues)
    hl_bad = ((df["bid_high"] < df["bid_low"]) | (df["ask_high"] < df["ask_low"]))
    ask_lt_bid = np.zeros(len(df), bool)
    invalid = np.zeros(len(df), bool)
    for f in ("open", "high", "low", "close"):
        ask = df[f"ask_{f}"].to_numpy(dtype=float, na_value=np.nan)
        bid = df[f"bid_{f}"].to_numpy(dtype=float, na_value=np.nan)
        ask_lt_bid |= ask < bid
        invalid |= ~np.isfinite(ask) | ~np.isfinite(bid)
    duplicates = t.duplicated()
    non_increasing = t.diff() <= pd.Timedelta(0)
    time_error = duplicates | non_increasing
    price_error = hl_bad | ask_lt_bid | invalid
    if issues is not None:
        _record_ranges(issues, "time", t[time_error])
        _record_ranges(issues, "price", t[price_error])
    return {
        "rows": int(len(df)),
        "first": str(t.min()), "last": str(t.max()),
        "sources": {k: int(v) for k, v in df["source"].value_counts().items()},
        "duplicates": int(duplicates.sum()),
        "non_increasing": int(non_increasing.sum()),
        "high_lt_low": int(hl_bad.sum()),
        "ask_lt_bid": int(ask_lt_bid.sum()),
        "anomaly_rows": int((time_error | price_error).sum()),
        "gaps": gaps, "longest_gap_min": longest,
        "spread_median_pips": round(float(spread.median()), 2),
        "spread_p95_pips": round(float(spread.quantile(0.95)), 2),
    }


def year_grid(times: pd.Series, year: int, all_years: list[int]):
    """年度缺口網格：中間年份覆蓋整年；首年從數據起點、末年到數據終點。

    只在當年首根到末根之間找缺口，會漏掉年初/年末缺失和跨年缺口（2026-11-22 審計 A8）。
    跨年缺口按所在年份分別計入。
    """
    if len(times) == 0:
        return None, None
    tz = pd.DatetimeIndex(times).tz
    first = pd.Timestamp(f"{year}-01-01", tz=tz)
    last = pd.Timestamp(f"{year + 1}-01-01", tz=tz) - pd.Timedelta(minutes=1)
    start = first if year != all_years[0] else pd.DatetimeIndex(times).min().floor("min")
    end = last if year != all_years[-1] else pd.DatetimeIndex(times).max().floor("min")
    return start, end


def build(data_dir: Path, symbols: dict, gap_minutes: int) -> dict:
    out = {"gap_minutes": gap_minutes, "symbols": {}}
    for sym, spec in symbols.items():
        stats = store.load_stats(data_dir, sym)
        years = {}
        by_src = {}
        all_years = sorted(store.years_available(data_dir, sym))
        for y in all_years:
            df = store.read_m1(data_dir, sym, years=[y])
            ys = year_stats(df, spec, gap_minutes, *year_grid(df["time"], y, all_years))
            imp = stats.get(str(y), {}).get("archive", {})
            ys["filler_dropped"] = imp.get("filler_dropped", 0)
            ys["raw_duplicates"] = imp.get("raw_duplicates", 0)
            ys["raw_non_increasing"] = imp.get("raw_non_increasing", 0)
            years[str(y)] = ys
            for src, part in df.groupby("source"):
                by_src.setdefault(src, []).append((part["ask_close"] - part["bid_close"]) / spec["pip_size"])
        src_summary = {}
        for src, parts in by_src.items():
            s = pd.concat(parts)
            src_summary[src] = {"rows": int(len(s)),
                                "spread_median_pips": round(float(s.median()), 2),
                                "spread_p95_pips": round(float(s.quantile(0.95)), 2)}
        out["symbols"][sym] = {"years": years, "by_source": src_summary}
    return out


def derived_summary(data_dir: Path, symbols) -> dict:
    from .resample import TIMEFRAMES
    out = {}
    for sym in symbols:
        for tf in TIMEFRAMES:
            files = sorted((Path(data_dir) / "derived" / tf / sym).glob("*.parquet"))
            n = sum(len(pd.read_parquet(f, columns=["open_time"])) for f in files)
            out.setdefault(sym, {})[tf] = n
    return out


def to_markdown(rep: dict) -> str:
    L = ["# 數據質量報告", "",
         f"- 缺口口徑：交易時段內連續缺失 > {rep['gap_minutes']} 分鐘算一個缺口；"
         "週末與日內休市按 config/symbols.yaml 的 session（紐約時間）排除；節假日未排除。",
         "- 點差：(ask_close − bid_close) ÷ pip_size，單位為點。",
         "- 重複/非遞增：「源」為歷史包原始數據，「庫」為入庫後文件。",
         "- volume：歷史包為成交量（小數），OANDA 為報價次數（整數），不可跨來源比較。", ""]
    for sym, s in rep["symbols"].items():
        L += [f"## {sym}", "",
              "| 年 | 行數 | 首 | 末 | 來源 | 剔除填平 | 重複 源/庫 | 非遞增 源/庫 | high<low | ask<bid | 缺口數 | 最長缺口(分) | 點差中位 | 點差P95 |",
              "|---|---:|---|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|"]
        for y, r in s["years"].items():
            src = ", ".join(f"{k} {v}" for k, v in r["sources"].items())
            L.append(f"| {y} | {r['rows']} | {r['first'][:16]} | {r['last'][:16]} | {src} | "
                     f"{r['filler_dropped']} | {r['raw_duplicates']}/{r['duplicates']} | "
                     f"{r['raw_non_increasing']}/{r['non_increasing']} | {r['high_lt_low']} | "
                     f"{r['ask_lt_bid']} | {r['gaps']} | {r['longest_gap_min']} | "
                     f"{r['spread_median_pips']} | {r['spread_p95_pips']} |")
        L += ["", "按來源：", "", "| 來源 | 行數 | 點差中位 | 點差P95 |", "|---|---:|---:|---:|"]
        for src, r in s["by_source"].items():
            L.append(f"| {src} | {r['rows']} | {r['spread_median_pips']} | {r['spread_p95_pips']} |")
        L.append("")
    if rep.get("derived"):
        L += ["## 派生週期行數", "", "| 品種 | " + " | ".join(next(iter(rep["derived"].values())).keys()) + " |"]
        L.append("|---|" + "---:|" * len(next(iter(rep["derived"].values()))))
        for sym, d in rep["derived"].items():
            L.append(f"| {sym} | " + " | ".join(str(v) for v in d.values()) + " |")
        L.append("")
    return "\n".join(L)


def write(rep: dict, reports_dir: Path) -> tuple[Path, Path]:
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    md, js = reports_dir / "data_quality.md", reports_dir / "data_quality.json"
    md.write_text(to_markdown(rep), encoding="utf-8")
    js.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    return md, js
