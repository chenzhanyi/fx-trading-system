"""主 K 線落盤：data/master/<品種>/m1/day/YYYY-MM-DD.parquet。

- 只追加：新行時間必須晚於已發布的最後一行，已發布行逐行不變（寫前比對）。
- 鏈式雜湊：每行 master_chain = sha256(上一行 chain + 本行正規化內容)，verify 可重算。
- 寫入以 os.replace 原子替換；讀者看到的永遠是完整舊檔或完整新檔。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pandas as pd

from ..bridge.livestore import PRICE_COLS
from .core import MIN_NS, NS, merge_ranges_ns

GENESIS = "0" * 64
FLOAT_COLS = [*PRICE_COLS, "ticks", "spread_close", "spread_max", "spread_avg", "spread_n", "ask_spread_pts",
              "ask_reference_n", "ask_reference_sessions", "point", "digits", "offset_s"]
TEXT_COLS = ["kind", "source", "ask_rule", "ask_provenance", "master_basis", "master_flags", "master_evidence",
             "master_policy_sha256", "master_chain"]
TIME_COLS = ["time", "recv_time", "master_decided_at"]
MASTER_COLS = ["time", "kind", "source", *FLOAT_COLS, "backfill", "recv_time", "ask_rule", "ask_provenance",
               "master_basis", "master_flags", "master_decided_at", "master_evidence", "master_policy_sha256",
               "master_chain"]
# master_flags：逗號分隔、排序後的標記（空字串＝無）：deviant_rejected / sources_disagree / unchecked /
# degraded_source / network_outage。


class ImmutableViolation(RuntimeError):
    pass


def _canon(value):
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return None if pd.isna(value) else int(value.value)
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, (np.integer, int)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return None if not math.isfinite(float(value)) else repr(float(value))
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return str(value)


def row_digest(row: dict) -> str:
    body = {col: _canon(row.get(col)) for col in MASTER_COLS if col != "master_chain"}
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def chain_next(prev: str, row: dict) -> str:
    return hashlib.sha256((prev + row_digest(row)).encode("utf-8")).hexdigest()


def normalize(frame: pd.DataFrame) -> pd.DataFrame:
    out = pd.DataFrame(index=range(len(frame)))
    frame = frame.reset_index(drop=True)
    for col in MASTER_COLS:
        values = frame[col] if col in frame else pd.Series([None] * len(frame))
        if col in TIME_COLS:
            out[col] = pd.to_datetime(values, utc=True, errors="coerce").dt.as_unit("ns")
        elif col in FLOAT_COLS:
            out[col] = pd.to_numeric(values, errors="coerce").astype("float64")
        elif col == "backfill":
            out[col] = values.astype(object).where(values.notna(), False).astype(bool)
        else:
            out[col] = pd.Series([None if v is None or (isinstance(v, float) and math.isnan(v)) else str(v)
                                  for v in values], dtype=object)
    return out


# 日檔讀取快取的上限（份）。影子／fx-next 每 5 秒對每條管線讀一次近幾天的日檔，
# 休市時檔案完全不變，卻每次重新解析 parquet 並 normalize（實測佔推進耗時的大半）。
READ_CACHE_FILES = 64


# 跨平台獨占鎖：POSIX 照舊 fcntl.flock；Windows（工作站影子，E2）用 msvcrt.locking 鎖第 0 個位元組。
# fcntl 只在 POSIX 分支裡 import：工作站 import 本模組時不能碰它。
_WIN_LOCK_RETRY_S = 0.05
_IS_NT = os.name == "nt"


def _lock_file(handle, blocking: bool) -> bool:
    if _IS_NT:
        import msvcrt
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if not blocking:
                    return False
                time.sleep(_WIN_LOCK_RETRY_S)
    import fcntl
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return True


def _unlock_file(handle):
    if _IS_NT:
        import msvcrt
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl
    fcntl.flock(handle, fcntl.LOCK_UN)


class MasterStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._cache: OrderedDict[Path, tuple[tuple, pd.DataFrame]] = OrderedDict()
        self._cache_lock = threading.Lock()

    def sym_dir(self, symbol: str) -> Path:
        return self.root / symbol

    def day_dir(self, symbol: str) -> Path:
        return self.sym_dir(symbol) / "m1" / "day"

    def day_files(self, symbol: str) -> list[Path]:
        d = self.day_dir(symbol)
        return sorted(d.glob("????-??-??.parquet")) if d.exists() else []

    @contextmanager
    def lock(self, symbol: str, *, blocking=True):
        self.sym_dir(symbol).mkdir(parents=True, exist_ok=True)
        with open(self.sym_dir(symbol) / ".lock", "a+") as handle:
            if not _lock_file(handle, blocking):
                yield False
                return
            try:
                yield True
            finally:
                _unlock_file(handle)

    def _read_file(self, path: Path) -> pd.DataFrame:
        """按檔案簽名（裝置、inode、ctime、mtime、大小）快取 normalize 後的結果。

        日檔只經 append 的「寫暫存檔再 os.replace」改變，換檔即換 inode，簽名必變。
        回傳 .copy()：pandas 寫時複製下近乎零成本，呼叫方改動不會碰到快取。"""
        with open(path, "rb") as handle:
            # 簽名與內容都取自同一個已打開的 handle：按路徑讀時 pyarrow 會多次打開檔案，
            # 寫者在其間 os.replace 會讓舊 footer 套到新檔上（"Page was smaller than expected"）。
            st = os.fstat(handle.fileno())
            signature = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
            with self._cache_lock:
                hit = self._cache.get(path)
                if hit is not None and hit[0] == signature:
                    self._cache.move_to_end(path)
                    return hit[1].copy()
            frame = normalize(pd.read_parquet(handle))
        with self._cache_lock:
            self._cache[path] = (signature, frame)
            self._cache.move_to_end(path)
            while len(self._cache) > READ_CACHE_FILES:
                self._cache.popitem(last=False)
        return frame.copy()

    def read(self, symbol: str, start=None, end=None, *, kinds=("bar",)) -> pd.DataFrame:
        start = None if start is None else pd.Timestamp(start).tz_convert("UTC") if pd.Timestamp(start).tzinfo \
            else pd.Timestamp(start).tz_localize("UTC")
        end = None if end is None else pd.Timestamp(end).tz_convert("UTC") if pd.Timestamp(end).tzinfo \
            else pd.Timestamp(end).tz_localize("UTC")
        frames = []
        for path in self.day_files(symbol):
            day = pd.Timestamp(path.stem, tz="UTC")
            if start is not None and day + pd.Timedelta(days=1) <= start:
                continue
            if end is not None and day >= end:
                continue
            frames.append(self._read_file(path))
        if not frames:
            return normalize(pd.DataFrame(columns=MASTER_COLS))
        out = pd.concat(frames, ignore_index=True)
        if start is not None:
            out = out.loc[out["time"] >= start]
        if end is not None:
            out = out.loc[out["time"] < end]
        if kinds is not None:
            out = out.loc[out["kind"].isin(kinds)]
        return out.reset_index(drop=True)

    def frontier(self, symbol: str):
        """(最後發布分鐘, decided_at, chain)；尚未發布 ⟹ None。"""
        for path in reversed(self.day_files(symbol)):
            frame = self._read_file(path)
            if len(frame):
                last = frame.iloc[-1]
                return last["time"], last["master_decided_at"], last["master_chain"]
        return None

    def empty_ranges(self, symbol: str, since=None) -> list[tuple[int, int]]:
        """主 K 線發布的 empty 分鐘，合併成 [a, b)（UTC 秒）。"""
        frame = self.read(symbol, start=since, kinds=("empty",))
        if frame.empty:
            return []
        starts = frame["time"].astype("int64").to_numpy()
        ranges = merge_ranges_ns((int(a), int(a) + MIN_NS) for a in starts)
        return [(a // NS, b // NS) for a, b in ranges]

    def append(self, symbol: str, rows: pd.DataFrame):
        """追加已鏈好的行；違反時間順序或改動已發布行 ⟹ ImmutableViolation，不寫任何檔。"""
        if rows.empty:
            return 0
        rows = normalize(rows)
        if not rows["time"].is_monotonic_increasing or rows["time"].duplicated().any():
            raise ImmutableViolation("新行必須嚴格按時間遞增")
        front = self.frontier(symbol)
        prev = GENESIS if front is None else front[2]
        if front is not None and rows["time"].iloc[0] <= front[0]:
            raise ImmutableViolation(f"已發布到 {front[0].isoformat()}，不可改寫 {rows['time'].iloc[0].isoformat()}")
        decided = rows["master_decided_at"]
        if decided.isna().any() or not decided.is_monotonic_increasing or (
                front is not None and decided.iloc[0] < front[1]):
            raise ImmutableViolation("決策時刻必須隨分鐘不倒退（按時間順序發布）")
        for row in rows.to_dict("records"):
            if chain_next(prev, row) != row["master_chain"]:
                raise ImmutableViolation(f"{row['time'].isoformat()} 的鏈式雜湊不符")
            prev = row["master_chain"]
        self.day_dir(symbol).mkdir(parents=True, exist_ok=True)
        days = rows["time"].dt.strftime("%Y-%m-%d")
        staged = []
        for day, part in rows.groupby(days, sort=True):
            path = self.day_dir(symbol) / f"{day}.parquet"
            old = self._read_file(path) if path.exists() else normalize(pd.DataFrame(columns=MASTER_COLS))
            if len(old) and part["time"].iloc[0] <= old["time"].iloc[-1]:
                raise ImmutableViolation(f"{path.name} 已有較晚的行")
            merged = pd.concat([old, part], ignore_index=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            merged.to_parquet(tmp, index=False)
            check = self._read_file(tmp)
            if len(old) and row_digest(check.iloc[len(old) - 1].to_dict()) != row_digest(old.iloc[-1].to_dict()):
                tmp.unlink(missing_ok=True)
                raise ImmutableViolation(f"{path.name} 寫回後已發布行改變")
            staged.append((tmp, path))
        for tmp, path in staged:
            os.replace(tmp, path)
        return len(rows)

    def verify_chain(self, symbol: str) -> dict:
        prev, n, bad = GENESIS, 0, []
        last_time = None
        for path in self.day_files(symbol):
            for row in self._read_file(path).to_dict("records"):
                if last_time is not None and row["time"] <= last_time:
                    bad.append({"time": row["time"].isoformat(), "error": "time_not_increasing"})
                if chain_next(prev, row) != row["master_chain"]:
                    bad.append({"time": row["time"].isoformat(), "error": "chain_mismatch"})
                prev, last_time, n = row["master_chain"], row["time"], n + 1
        return {"rows": n, "ok": not bad, "errors": bad[:50], "error_count": len(bad)}
