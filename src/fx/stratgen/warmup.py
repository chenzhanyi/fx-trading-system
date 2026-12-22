"""依規則單與起跑前實際收盤的行情，決定研究回測的預載天數。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby
from pathlib import Path

import pandas as pd

from ..data import store
from ..data.resample import bucket_bounds
from .sheet import SHEET_NAME, TIMEFRAMES, eval_lookback, param_default, parse


@dataclass(frozen=True)
class Warmup:
    days: int
    missing: tuple[str, ...] = ()

    @property
    def warning(self) -> str:
        if not self.missing:
            return ""
        return "起跑前歷史不足（" + "、".join(self.missing) + "），部分指標需在回測開始後才能就緒。"


def requirements(sheet, variants) -> dict[str, int]:
    """同批參數共用最長預載區間，讓各候選的行情快照一致。"""
    defaults = {p.name: param_default(p) for p in sheet.params}
    needed = {}
    for overrides in variants:
        params = {**defaults, **overrides}
        for row in sheet.data_rows:
            if row.tf in TIMEFRAMES:
                count = eval_lookback(row.lookback, params)
                needed[row.tf] = max(needed.get(row.tf, 0), count)
    return needed


def _measure(times, start, minimum, required):
    times = times[times + pd.Timedelta(minutes=1) <= start].drop_duplicates().sort_values()
    days, missing = minimum, []
    for tf, count in required:
        if tf == "M1" or times.empty:
            opens = times
        else:
            # H4、D1 的紐約交易日邊界都落在 UTC 整點，先縮到小時再換算。
            sample = times.dt.floor("h").drop_duplicates() if tf in ("H4", "D1") else times
            o, c = bucket_bounds(sample, tf)
            opens = o[c <= start].drop_duplicates()
        if len(opens) < count:
            missing.append(f"{tf} 缺 {count - len(opens)} 根")
        if not opens.empty:
            first = opens.iloc[-min(count, len(opens))]
            days = max(days, math.ceil((start - first) / pd.Timedelta(days=1)))
    return Warmup(days, tuple(missing))


@lru_cache(maxsize=256)
def _from_files(files, start, minimum, required):
    # 快取只保存天數與不足原因。增量、補檔或年度檔變動會產生不同的鍵。
    chunks = []
    plan = _measure(pd.Series(dtype="datetime64[ns, UTC]"), start, minimum, required)
    for _, group in groupby(reversed(files), key=lambda item: item[0].stem[:4]):
        paths = [item[0] for item in group][::-1]
        part = store.merge_parts(paths, columns=["time"], filters=[("time", "<", start)])
        if part.empty:
            continue
        chunks.append(part["time"])
        plan = _measure(pd.concat(chunks, ignore_index=True), start, minimum, required)
        if not plan.missing:
            break
    return plan


def resolve(code_dir, start, minimum, *, data_dir, symbol, variants=None, m1=None, sheet=None) -> Warmup:
    """僅查起跑前的正式 M1 時戳，不讀工作站估價，也不以未來資料補暖機。"""
    if sheet is None:
        path = Path(code_dir) / SHEET_NAME
        if not path.is_file():
            return Warmup(minimum)
        sheet = parse(path)
    required = tuple(sorted(requirements(sheet, variants if variants is not None else [{}]).items()))
    if not required:
        return Warmup(minimum)
    start = pd.Timestamp(start)
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    if m1 is not None:
        return _measure(pd.to_datetime(m1["time"], utc=True), start, minimum, required)
    last = start - pd.Timedelta(minutes=1)
    files = []
    for path in store.m1_files(data_dir, symbol):
        if int(path.stem[:4]) > last.year or ("-" in path.stem and path.stem > last.strftime("%Y-%m")):
            continue
        stat = path.stat()
        files.append((path, stat.st_size, stat.st_mtime_ns, stat.st_ino))
    return _from_files(tuple(files), start, minimum, required)
