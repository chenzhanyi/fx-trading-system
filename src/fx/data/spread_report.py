"""Raw archive/live spread summaries and a reproducible Markdown/JSON report."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from . import config, quality, store
from ..bridge.livestore import LiveStore

_STAT_NAMES = ("n", "median", "mean", "p10", "p90", "p99")


def _groups(by: Iterable[str] | None) -> list[str]:
    keys = list(by or ())
    allowed = {"source", "year", "hour"}
    if any(k not in allowed for k in keys) or len(set(keys)) != len(keys):
        raise ValueError("by 只接受不重複的 source、year、hour")
    return keys


def _prep(frame: pd.DataFrame, session: dict | None) -> pd.DataFrame:
    if frame.empty:
        out = frame.copy()
        for col in ("year", "hour"):
            if col not in out:
                out[col] = pd.Series(dtype="int64")
        return out
    out = frame.copy()
    out["time"] = pd.to_datetime(out["time"], utc=True)
    if session is not None:
        out = out.loc[quality.open_mask(pd.DatetimeIndex(out["time"]), session)].copy()
    out["year"] = out["time"].dt.year.astype("int64")
    out["hour"] = out["time"].dt.hour.astype("int64")
    return out


def _session_for_pip(pip_size: float) -> dict:
    matches = [spec.get("session") for spec in config.symbols().values()
               if spec.get("session") and np.isclose(float(spec.get("pip_size", np.nan)), pip_size)]
    # Identical sessions are unambiguous even when several symbols share pip size.
    unique = {json.dumps(s, sort_keys=True) for s in matches}
    if len(unique) == 1:
        return json.loads(next(iter(unique)))
    if not matches:
        raise ValueError("session 必須明確指定；pip_size 無法對應 config/symbols.yaml 品種")
    raise ValueError("session 必須明確指定；pip_size 對應多種交易時段")


def _summarize(frame: pd.DataFrame, values: pd.Series, keys: list[str], name: str) -> pd.DataFrame:
    work = frame[keys].copy() if keys else pd.DataFrame(index=frame.index)
    work["_value"] = pd.to_numeric(values, errors="coerce").to_numpy()
    work = work.replace([np.inf, -np.inf], np.nan).dropna(subset=["_value"])
    cols = [*keys, *[f"{name}_{s}" for s in _STAT_NAMES]]
    if work.empty:
        return pd.DataFrame(columns=cols)
    if not keys:
        work["_group"] = 0
        grouper = "_group"
    else:
        grouper = keys[0] if len(keys) == 1 else keys
    rows = []
    for key, part in work.groupby(grouper, sort=True, dropna=False):
        key_tuple = key if isinstance(key, tuple) else (key,)
        vals = part["_value"].astype(float)
        row = dict(zip(keys, key_tuple)) if keys else {}
        row.update({f"{name}_n": int(len(vals)), f"{name}_median": float(vals.median()),
                    f"{name}_mean": float(vals.mean()),
                    f"{name}_p10": float(vals.quantile(.10)), f"{name}_p90": float(vals.quantile(.90)),
                    f"{name}_p99": float(vals.quantile(.99))})
        rows.append(row)
    result = pd.DataFrame(rows)
    return result.reindex(columns=cols)


def m1_spread_stats(m1: pd.DataFrame, pip_size: float, *,
                    by=("source", "year"), session: dict | None = None) -> pd.DataFrame:
    """Summarize ask_close-bid_close in pips. Optional `hour` means UTC clock hour."""
    if not np.isfinite(pip_size) or pip_size <= 0:
        raise ValueError("pip_size 必須為正數")
    if session is None:
        session = _session_for_pip(float(pip_size))
    keys = _groups(by)
    data = _prep(m1, session)
    if data.empty:
        return pd.DataFrame(columns=[*keys, *[f"spread_{s}" for s in _STAT_NAMES]])
    if "source" not in data and "source" in keys:
        raise ValueError("m1 必須包含 source 欄")
    spread = (pd.to_numeric(data["ask_close"], errors="coerce") -
              pd.to_numeric(data["bid_close"], errors="coerce")) / float(pip_size)
    return _summarize(data, spread, keys, "spread")


def _read_archive_spreads(data_dir: Path, symbol: str, years=None) -> pd.DataFrame:
    """Read only the columns used by this report from the historical parquet files."""
    available = store.years_available(data_dir, symbol)
    selected = sorted(set(available if years is None else years).intersection(available))
    pieces = [pd.read_parquet(store.m1_dir(data_dir, symbol) / f"{year}.parquet",
                              columns=["time", "bid_close", "ask_close", "source"])
              for year in selected]
    return pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame(
        columns=["time", "bid_close", "ask_close", "source"])


def live_spread_stats(live_df: pd.DataFrame, pip_size: float, *, point: float | None = None,
                      by=("year",), session: dict | None = None) -> pd.DataFrame:
    """Summarize close quote spread and separately stored spread_avg (points).

    spread_avg is converted row-by-row with row `point`, falling back to the
    supplied `point`; reconstructed backfill asks retain their stored provenance.
    """
    if not np.isfinite(pip_size) or pip_size <= 0:
        raise ValueError("pip_size 必須為正數")
    if session is None:
        session = _session_for_pip(float(pip_size))
    keys = _groups(by)
    data = _prep(live_df, session)
    if data.empty:
        return pd.DataFrame(columns=[*keys, *[f"spread_{s}" for s in _STAT_NAMES],
                                     *[f"spread_avg_{s}" for s in _STAT_NAMES], "backfill_n", "live_n"])
    if "source" not in data and "source" in keys:
        raise ValueError("live_df 必須包含 source 欄，否則請在 by 中省略 source")
    if {"ask_close", "bid_close"}.issubset(data.columns):
        close = (pd.to_numeric(data["ask_close"], errors="coerce") -
                 pd.to_numeric(data["bid_close"], errors="coerce")) / float(pip_size)
        result = _summarize(data, close, keys, "spread")
    else:
        result = pd.DataFrame(columns=[*keys, *[f"spread_{s}" for s in _STAT_NAMES]])
    if "spread_avg" in data:
        row_point = pd.to_numeric(data.get("point", pd.Series(np.nan, index=data.index)), errors="coerce")
        if point is not None:
            if not np.isfinite(point) or point <= 0:
                raise ValueError("point 必須為正數")
            row_point = row_point.fillna(float(point))
        row_point = row_point.where(row_point > 0)
        avg = pd.to_numeric(data["spread_avg"], errors="coerce") * row_point / float(pip_size)
        avg_stats = _summarize(data, avg, keys, "spread_avg")
        result = result.merge(avg_stats, on=keys, how="outer") if keys else pd.concat(
            [result.reset_index(drop=True), avg_stats.reset_index(drop=True)], axis=1)
    else:
        for col in [f"spread_avg_{s}" for s in _STAT_NAMES]:
            result[col] = np.nan
    if "backfill" in data:
        flags = data.assign(_bf=data["backfill"].fillna(False).astype(bool))
        grouper = keys[0] if len(keys) == 1 else keys if keys else None
        if grouper is None:
            result["backfill_n"] = int(flags["_bf"].sum())
            result["live_n"] = int((~flags["_bf"]).sum())
        else:
            counts = flags.groupby(grouper, dropna=False)["_bf"].agg(backfill_n="sum", total_n="size").reset_index()
            counts["live_n"] = counts["total_n"] - counts["backfill_n"]
            result = result.merge(counts.drop(columns="total_n"), on=keys, how="outer")
    else:
        result["backfill_n"] = 0
        result["live_n"] = result.get("spread_n", 0)
    if "spread_n" in result:
        result["spread_n"] = result["spread_n"].fillna(0).astype("int64")
    if "spread_avg_n" in result:
        result["spread_avg_n"] = result["spread_avg_n"].fillna(0).astype("int64")
    return result


def compare(observed: pd.DataFrame, archive_baseline: float | None, *,
            keys=("source", "year"), value_col: str = "spread_median") -> pd.DataFrame:
    """Compare grouped medians to pooled raw archive median.

    A result is different only when ratio is strictly above 2 or below 0.5.
    A missing/zero baseline or missing group median yields null ratio and flag.
    """
    rows = []
    baseline = float(archive_baseline) if archive_baseline is not None and np.isfinite(archive_baseline) else None
    for row in observed.to_dict(orient="records"):
        median = row.get(value_col)
        median = float(median) if median is not None and np.isfinite(median) else None
        ratio = median / baseline if median is not None and baseline not in (None, 0.0) else None
        rows.append({**{k: row.get(k) for k in keys}, "group_median": median,
                     "archive_pooled_median": baseline, "ratio": round(ratio, 12) if ratio is not None else None,
                     "different": bool(ratio is not None and (ratio > 2.0 or ratio < 0.5)) if ratio is not None else None,
                     "comparison_status": "compared" if ratio is not None else ("missing_group" if median is None else "missing_or_zero_baseline")})
    return pd.DataFrame(rows, columns=[*keys, "group_median", "archive_pooled_median", "ratio", "different", "comparison_status"])


def _records(df: pd.DataFrame) -> list[dict]:
    if df.empty:
        return []
    return json.loads(df.to_json(orient="records", date_format="iso"))


def build(data_dir: Path, symbol: str, years=None, live_source: str | None = None) -> dict:
    """Read raw archive and live records (including backfill) and assemble report."""
    spec = config.symbol(symbol)
    session, pip = spec["session"], float(spec["pip_size"])
    years = sorted({int(y) for y in years}) if years else None
    archive = _read_archive_spreads(data_dir, symbol, years)
    archive_open = _prep(archive, session)
    archive_spread = ((pd.to_numeric(archive_open["ask_close"], errors="coerce") -
                       pd.to_numeric(archive_open["bid_close"], errors="coerce")) / pip)
    archive_spread = archive_spread.replace([np.inf, -np.inf], np.nan)
    valid_archive = archive_spread.notna()
    archive_stats = _summarize(archive_open.loc[valid_archive], archive_spread.loc[valid_archive],
                               ["source", "year"], "spread")
    settings_live = config.settings().get("bridge", {}).get("live_dir", "data/live")
    live_root = Path(os.environ.get("FX_LIVE_DIR") or
                     (Path(data_dir) / "live" if settings_live == "data/live" else settings_live))
    if not live_root.is_absolute():
        live_root = config.ROOT / live_root
    live_store = LiveStore(live_root)
    sources = [live_source] if live_source else live_store.sources()
    live_parts = []
    for src in sources:
        if years:
            year_parts = []
            for year in years:
                year_parts.append(live_store.read(src, symbol, start=f"{int(year)}-01-01T00:00:00Z",
                                                  end=f"{int(year) + 1}-01-01T00:00:00Z"))
            part = pd.concat([p for p in year_parts if len(p)], ignore_index=True) if any(len(p) for p in year_parts) else pd.DataFrame()
        else:
            part = live_store.read(src, symbol)
        if len(part):
            part = part.copy()
            part["source"] = src
            live_parts.append(part)
    live = pd.concat(live_parts, ignore_index=True) if live_parts else pd.DataFrame()
    live_stats = live_spread_stats(live, pip, by=("source", "year"), session=session)
    baseline_rows = archive.loc[archive["source"] == "archive"] if "source" in archive else archive.iloc[:0]
    baseline_spread = archive_spread.loc[archive_open["source"].eq("archive") & valid_archive]
    pooled = float(baseline_spread.median()) if len(baseline_spread) else None
    comparisons = _records(compare(live_stats, pooled)) + _records(compare(archive_stats, pooled))
    hints = []
    if archive.empty:
        hints.append(f"歷史 M1 無可用資料；請確認 data/m1/{symbol}/ 下已有年度 parquet 檔（目前資料目錄：{data_dir}/m1/{symbol}/）。")
    elif baseline_rows.empty or pooled is None:
        hints.append("有歷史 M1，但 source=archive 無可用開市時段樣本；live 點差無法建立歷史基準。")
    if not archive.empty and not valid_archive.any():
        hints.append("已找到歷史 M1，但開市時段內沒有有限的收盤報價點差樣本。")
    if live.empty:
        hints.append(f"實時 M1 無可用資料；請確認 FX_LIVE_DIR 或 {live_root}/<來源>/{symbol}/m1/ 下有年度檔或日期分片。")
    return {"symbol": symbol, "pip_size": pip, "years": years, "live_source": live_source,
            "session_applied": True,
            "spread_definition": "(ask_close - bid_close) / pip_size",
            "hour_definition": "bar 時間戳的 UTC 小時（僅 by 明確包含 hour 時輸出）",
            "comparison_rule": "各來源/年度分組中位數與開市時段 source=archive 的合併中位數比較；比值嚴格大於 2 或小於 0.5 標記差異；基準為零或缺失時比值與標記為 null",
            "archive": _records(archive_stats), "archive_pooled_median": pooled,
            "archive_baseline_status": "available" if pooled is not None else ("historical_missing" if archive.empty else "archive_source_missing_or_no_valid_open_rows"),
            "live": _records(live_stats), "comparison": comparisons, "hints": hints}


def to_markdown(rep: dict) -> str:
    labels = {
        "source": "來源", "year": "UTC 年", "hour": "UTC 小時", "n": "樣本數",
        "spread_n": "收盤點差樣本數", "spread_median": "收盤點差中位數(pip)",
        "spread_mean": "收盤點差平均(pip)", "spread_p10": "收盤點差P10(pip)",
        "spread_p90": "收盤點差P90(pip)", "spread_p99": "收盤點差P99(pip)",
        "spread_avg_n": "平均點差樣本數", "spread_avg_median": "spread_avg中位數(pip)",
        "spread_avg_mean": "spread_avg平均(pip)", "spread_avg_p10": "spread_avg P10(pip)",
        "spread_avg_p90": "spread_avg P90(pip)", "spread_avg_p99": "spread_avg P99(pip)",
        "backfill_n": "補發樣本數", "live_n": "即時樣本數", "group_median": "分組中位數(pip)",
        "archive_pooled_median": "歷史基準中位數(pip)", "ratio": "中位數比值",
        "different": "差異超過二倍", "comparison_status": "比較狀態",
    }
    statuses = {"compared": "已比較", "missing_group": "分組樣本缺失",
                "missing_or_zero_baseline": "歷史基準為零或缺失"}

    def table(records: list[dict]) -> list[str]:
        if not records:
            return ["無可用資料。"]
        columns = list(records[0])
        lines = ["| " + " | ".join(labels.get(c, c) for c in columns) + " |",
                 "|" + "|".join("---" for _ in columns) + "|"]
        for row in records:
            vals = []
            for col in columns:
                value = row.get(col)
                if col == "different" and value is not None:
                    value = "是" if value else "否"
                if col == "comparison_status" and value in statuses:
                    value = statuses[value]
                vals.append("" if value is None else str(value))
            lines.append("| " + " | ".join(vals) + " |")
        return lines

    lines = [f"# 點差報告：{rep['symbol']}", "",
             f"- 點差定義：{rep['spread_definition']}。統計值單位為 pip。",
             f"- 時段：依 config/symbols.yaml 的 session（紐約時間）排除休市；hour 分組（如啟用）採 UTC。",
             "- live 的 spread_avg 是接收端儲存的平均點數，按每列 point 轉成 pip；backfill 行保留並另外計數。",
             f"- 比較規則：{rep['comparison_rule']}。", ""]
    for title, key in (("歷史原始數據", "archive"), ("實時原始數據", "live")):
        lines += [f"## {title}", ""]
        records = rep.get(key, [])
        lines += table(records) + [""]
    lines += ["## 與歷史中位數比較", ""]
    comparisons = rep.get("comparison", [])
    if comparisons:
        lines += table(comparisons)
    else:
        lines.append("無實時數據可比較。")
    if rep.get("hints"):
        lines += ["", "## 數據提示", "", *[f"- {hint}" for hint in rep["hints"]]]
    return "\n".join(lines) + "\n"


def write(rep: dict, reports_dir: Path) -> tuple[Path, Path]:
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    js, md = reports_dir / f"{rep['symbol']}-spread.json", reports_dir / f"{rep['symbol']}-spread.md"
    md.write_text(to_markdown(rep), encoding="utf-8")
    js.write_text(json.dumps(rep, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return js, md
