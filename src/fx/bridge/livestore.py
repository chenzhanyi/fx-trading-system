"""實時 M1 落盤：與歷史數據分開，放 data/live/<來源>/<品種>/。

目錄
- m1/<年>.parquet          已合併的整年文件
- m1/day/<YYYY-MM-DD>.parquet  按 UTC 日期的當日分片（最近 KEEP_DAYS 天）
- m1_uncertain/<YYYY-MM-DD>.parquet  時間換算不了的補發根（不進正式數據，只留檔待查）

寫法
- 每收到一包，只重寫涉及的那一兩天的分片（每片最多 1440 行），不碰年文件。
- 早於 KEEP_DAYS 天的分片由 compact() 併入年文件後刪除；年文件一天最多重寫一次。
- 每次寫都是「同目錄臨時文件 → fsync → os.replace 原子改名 → fsync 目錄」：
  寫到一半崩潰只會留下臨時文件（下次啟動清掉），原文件不受影響；
  合併時先換年文件再刪分片，在兩步之間崩潰，下次再合併一次結果相同（去重是冪等的）。

去重與覆蓋（按 UTC 時間 time）
- 實時根（backfill=False）優先於補發根：補發根永遠不覆蓋已有的實時根；實時根覆蓋已有的補發根。
- 同一類之間，接收時間 recv_time 較晚的覆蓋較早的。
"""
from __future__ import annotations

import os
import re
import hashlib
import threading
from collections import OrderedDict
from pathlib import Path

import pandas as pd

KEEP_DAYS = 3
PRICE_COLS = [f"{s}_{f}" for s in ("bid", "ask") for f in ("open", "high", "low", "close")]
LIVE_COLS = ["time", *PRICE_COLS, "ticks", "spread_close", "spread_max", "spread_avg", "spread_n",
             "backfill", "ask_rule", "ask_spread_pts", "ask_reference_n", "ask_reference_sessions",
             "point", "digits", "recv_time", "offset_s",
             "offset_from", "time_server"]
UNCERTAIN_COLS = ["time_server", "bid_open", "bid_high", "bid_low", "bid_close", "ticks", "point", "digits",
                  "recv_time", "offset_now_s", "reason"]
SOURCE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
WORKSTATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")
SYMBOL_RE = re.compile(r"[A-Z0-9]{3,12}")
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def source_id(server_name: str, instance: str | None = None) -> str:
    """券商服務器名及可選發送端實例 → 來源目錄；無實例時保持舊標識。"""
    s = re.sub(r"[^a-z0-9]+", "-", (server_name or "").lower()).strip("-")[:48].strip("-")
    s = s or "unknown"
    if not isinstance(instance, str) or not instance:
        return s
    # Keep instance namespaces distinct even when server slugs are long or truncate.
    identity = (server_name or "") + "\0" + instance
    digest = hashlib.sha256(identity.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
    return f"{s[:33].rstrip('-') or 'unknown'}-i-{digest}"


def workstation_id(workstation: str) -> str:
    """校驗工作站代號並正規化為安全的來源目錄標識。"""
    if not isinstance(workstation, str) or not WORKSTATION_RE.fullmatch(workstation):
        raise ValueError(f"工作站代號格式不合法：{workstation!r}")
    sid = source_id(workstation)
    if not SOURCE_RE.fullmatch(sid):
        raise ValueError(f"工作站代號格式不合法：{workstation!r}")
    return sid


def _utc(x):
    if x is None:
        return None
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _fsync_dir(d: Path):
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}"
    try:
        df.to_parquet(tmp, index=False)
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    _fsync_dir(path.parent)


def read_parquet_once(path, **kwargs) -> pd.DataFrame:
    """只打開一次檔案的 ``pd.read_parquet``。

    以路徑呼叫時 pyarrow 會多次按路徑打開同一檔（先讀 footer、再讀資料頁）。寫者
    os.replace 換檔若落在兩次打開之間，舊 footer 會套在新檔的位移上，報
    ``OSError: Unexpected end of stream: Page was smaller (…) than expected (…)``
    （12-08/09 影子 fxcm-eur-cz1 那一次）。寫入端的原子替換擋不住這種讀法；從同一個
    handle 讀，讀到的永遠是同一個 inode 的完整內容。"""
    with open(path, "rb") as handle:
        return pd.read_parquet(handle, **kwargs)


def normalize(df: pd.DataFrame) -> pd.DataFrame:
    out = df.reindex(columns=LIVE_COLS).copy()
    out["time"] = pd.to_datetime(out["time"], utc=True).dt.as_unit("ns")
    out["recv_time"] = pd.to_datetime(out["recv_time"], utc=True).dt.as_unit("ns")
    for c in [*PRICE_COLS, "spread_close", "spread_max", "spread_avg", "ask_spread_pts", "point"]:
        out[c] = out[c].astype("float64")
    for c in ("ticks", "spread_n", "ask_reference_n", "ask_reference_sessions", "digits", "offset_s", "time_server"):
        out[c] = out[c].fillna(0).astype("int64")
    out["backfill"] = out["backfill"].astype(bool)
    out["ask_rule"] = out["ask_rule"].astype(str)
    out["offset_from"] = out["offset_from"].astype(str)
    return out


def dedup(df: pd.DataFrame) -> pd.DataFrame:
    """按 time 去重：實時根優先，同類後到的優先。"""
    if df.empty:
        return df.reset_index(drop=True)
    w = df.assign(_prio=(~df["backfill"].astype(bool)).astype(int))
    w = w.sort_values(["time", "_prio", "recv_time"], kind="stable")
    w = w.drop_duplicates("time", keep="last").drop(columns="_prio")
    return w.reset_index(drop=True)


def merge_counts(old: pd.DataFrame, new: pd.DataFrame) -> dict:
    """new 併入 old 會發生什麼：新增、覆蓋（補發→實時、同類重發）、被忽略（已有實時根時來的補發根）。"""
    if old.empty:
        return {"added": int(new["time"].nunique()), "replaced": 0, "ignored": 0}
    o = old.set_index("time")["backfill"]
    added = replaced = ignored = 0
    for t, bf in zip(new["time"], new["backfill"]):
        if t not in o.index:
            added += 1
        elif bool(bf) and not bool(o.loc[t]):
            ignored += 1
        else:
            replaced += 1
    return {"added": added, "replaced": replaced, "ignored": ignored}


READ_CACHE_FILES = 32


class LiveStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._cache: OrderedDict[Path, tuple[tuple, pd.DataFrame]] = OrderedDict()
        self._cache_lock = threading.Lock()

    def _read_part(self, f: Path, start, end, filters) -> pd.DataFrame:
        """等同 ``pd.read_parquet(f, filters=filters)``，但按檔案簽名快取未過濾的全檔、在記憶體裡篩時間。

        影子與主 K 線每 5 秒讀一次年歸檔與當日分片，休市時檔案完全不變。寫入一律經
        atomic_write_parquet（換 inode），簽名必變。時間欄不是帶時區的 datetime 時退回原讀法。"""
        with open(f, "rb") as handle:
            # 簽名取自已打開的同一個檔案（fstat），內容也從這個 handle 讀：寫者 os.replace 換檔時
            # 我們讀的仍是同一個 inode，簽名與內容一致。
            st = os.fstat(handle.fileno())
            signature = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
            with self._cache_lock:
                hit = self._cache.get(f)
                if hit is not None and hit[0] == signature:
                    self._cache.move_to_end(f)
                    raw = hit[1]
                else:
                    raw = None
            if raw is None:
                raw = pd.read_parquet(handle)
                with self._cache_lock:
                    self._cache[f] = (signature, raw)
                    self._cache.move_to_end(f)
                    while len(self._cache) > READ_CACHE_FILES:
                        self._cache.popitem(last=False)
            if not filters:
                return raw.copy()
            if "time" not in raw or not isinstance(raw["time"].dtype, pd.DatetimeTZDtype):
                handle.seek(0)
                return pd.read_parquet(handle, filters=filters)
        mask = pd.Series(True, index=raw.index)
        if start is not None:
            mask &= raw["time"] >= start
        if end is not None:
            mask &= raw["time"] < end
        return raw.loc[mask].reset_index(drop=True)

    def sym_dir(self, source: str, symbol: str) -> Path:
        if not SOURCE_RE.fullmatch(source or "") or not SYMBOL_RE.fullmatch(symbol or ""):
            raise ValueError("來源或品種名不合法")
        return self.root / source / symbol

    def sources(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and SOURCE_RE.fullmatch(p.name))

    def symbols(self, source: str) -> list[str]:
        d = self.root / source
        if not SOURCE_RE.fullmatch(source) or not d.is_dir():
            return []
        return sorted(p.name for p in d.iterdir() if p.is_dir() and SYMBOL_RE.fullmatch(p.name))

    def clean_tmp(self) -> int:
        """刪掉上次崩潰留下的臨時文件。"""
        n = 0
        if self.root.is_dir():
            for p in self.root.rglob(".*.tmp-*"):
                p.unlink(missing_ok=True)
                n += 1
        return n

    # ── 讀 ───────────────────────────────────────────
    def _day_files(self, d: Path) -> dict[str, Path]:
        dd = d / "m1" / "day"
        if not dd.is_dir():
            return {}
        return {p.stem: p for p in dd.glob("*.parquet") if DAY_RE.fullmatch(p.stem)}

    def read_day(self, source: str, symbol: str, day: str) -> pd.DataFrame:
        f = self.sym_dir(source, symbol) / "m1" / "day" / f"{day}.parquet"
        return normalize(read_parquet_once(f)) if f.exists() else normalize(pd.DataFrame(columns=LIVE_COLS))

    def read(self, source: str, symbol: str, start=None, end=None) -> pd.DataFrame:
        """[start, end) 的實時 M1（UTC），按查詢時間篩選年文件和分片後合併去重。"""
        d = self.sym_dir(source, symbol)
        start, end = _utc(start), _utc(end)
        parts = []
        filters = []
        if start is not None:
            filters.append(("time", ">=", start))
        if end is not None:
            filters.append(("time", "<", end))
        for day, f in sorted(self._day_files(d).items()):
            if start is not None and day < start.strftime("%Y-%m-%d"):
                continue
            if end is not None and day > end.strftime("%Y-%m-%d"):
                continue
            try:
                parts.append(self._read_part(f, start, end, filters))
            except FileNotFoundError:
                # 歸檔先更新年文件，再刪分片。
                continue
        archives = []
        for f in sorted((d / "m1").glob("[0-9][0-9][0-9][0-9].parquet")):
            y = int(f.stem)
            if (start is not None and y < start.year) or (end is not None and y > end.year):
                continue
            archives.append(self._read_part(f, start, end, filters))
        parts = [p for p in archives + parts if len(p)]
        if not parts:
            return empty_frame()
        return dedup(normalize(pd.concat(parts, ignore_index=True)))

    def read_canonical(self, source: str, symbol: str, session: dict, *, start=None, end=None,
                       max_lookback_days=42, max_sessions=5, window_minutes=5,
                       min_samples=10, min_sessions=2) -> pd.DataFrame:
        """Read a derived view with backfill asks rebuilt under current rules.

        The underlying day/year parquet files remain unchanged. When ``start`` is
        given, preceding data is loaded only as estimator context and excluded
        from the returned [start, end) range.
        """
        from .spread import reconstruct_backfill_asks
        query_start = _utc(start)
        context_start = (query_start - pd.Timedelta(days=max_lookback_days)) if query_start is not None else None
        raw = self.read(source, symbol, start=context_start, end=end)
        if raw.empty:
            return raw
        # Older backfill rows are only estimator targets if they fall in the
        # requested result. Keep context to observed live rows so frequent
        # shadow reads never recalculate thousands of historical backfills.
        targets = raw if query_start is None else raw.loc[raw["time"] >= query_start]
        context = raw.loc[~raw["backfill"]]
        work = pd.concat([context, targets.loc[targets["backfill"]]], ignore_index=True)
        rebuilt = reconstruct_backfill_asks(
            work, session, max_lookback_days=max_lookback_days, max_sessions=max_sessions,
            window_minutes=window_minutes, min_samples=min_samples, min_sessions=min_sessions)
        # Live target rows were already selected from raw and must remain byte
        # for byte equivalent in value; backfill targets come from the view.
        live_targets = targets.loc[~targets["backfill"]]
        rebuilt = pd.concat([live_targets, rebuilt.loc[rebuilt["backfill"]]], ignore_index=True)
        if end is not None:
            rebuilt = rebuilt.loc[rebuilt["time"] < _utc(end)]
        rebuilt = rebuilt.sort_values("time", kind="stable")
        return rebuilt.reset_index(drop=True)

    # ── 寫 ───────────────────────────────────────────
    def write(self, source: str, symbol: str, rows: pd.DataFrame) -> dict:
        """把一批根併入對應日期的分片（原子寫）；返回新增 / 覆蓋 / 忽略的根數。"""
        d = self.sym_dir(source, symbol)
        rows = normalize(rows)
        tot = {"added": 0, "replaced": 0, "ignored": 0}
        for day, part in rows.groupby(rows["time"].dt.strftime("%Y-%m-%d")):
            f = d / "m1" / "day" / f"{day}.parquet"
            old = normalize(pd.read_parquet(f)) if f.exists() else normalize(pd.DataFrame(columns=LIVE_COLS))
            if old.empty and (d / "m1" / f"{day[:4]}.parquet").exists():
                # 這一天已經合併進年文件（遲到的補發）：先把那天從年文件取出來，保證覆蓋規則一致
                yr = normalize(pd.read_parquet(d / "m1" / f"{day[:4]}.parquet"))
                old = yr[yr["time"].dt.strftime("%Y-%m-%d") == day]
            part = dedup(part)
            c = merge_counts(old, part)
            for k in tot:
                tot[k] += c[k]
            merged = dedup(pd.concat([old, part], ignore_index=True)) if len(old) else part
            atomic_write_parquet(merged, f)
        return tot

    def compact(self, source: str, symbol: str, today: str) -> list[str]:
        """把早於 today − KEEP_DAYS 天的分片併入年文件，再刪分片。返回合併了的日期。"""
        d = self.sym_dir(source, symbol)
        cutoff = (pd.Timestamp(today) - pd.Timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
        old_days = sorted(k for k in self._day_files(d) if k < cutoff)
        done = []
        for year in sorted({k[:4] for k in old_days}):
            ds = [k for k in old_days if k[:4] == year]
            yf = d / "m1" / f"{year}.parquet"
            parts = [pd.read_parquet(yf)] if yf.exists() else []
            parts += [pd.read_parquet(d / "m1" / "day" / f"{k}.parquet") for k in ds]
            parts = [p for p in parts if len(p)]
            if parts:
                atomic_write_parquet(dedup(normalize(pd.concat(parts, ignore_index=True))), yf)
            for k in ds:                       # 年文件已原子換好之後才刪分片
                (d / "m1" / "day" / f"{k}.parquet").unlink(missing_ok=True)
            done += ds
        return done

    def write_uncertain(self, source: str, symbol: str, rows: pd.DataFrame) -> int:
        d = self.sym_dir(source, symbol) / "m1_uncertain"
        if rows.empty:
            return 0
        rows = rows.reindex(columns=UNCERTAIN_COLS)
        day = pd.to_datetime(rows["recv_time"], utc=True).dt.strftime("%Y-%m-%d")
        n = 0
        for k, part in rows.groupby(day):
            f = d / f"{k}.parquet"
            old = pd.read_parquet(f) if f.exists() else None
            m = pd.concat([old, part], ignore_index=True) if old is not None and len(old) else part
            m = m.drop_duplicates("time_server", keep="last").sort_values("time_server").reset_index(drop=True)
            atomic_write_parquet(m, f)
            n += len(part)
        return n

    def count_uncertain(self, source: str, symbol: str) -> int:
        d = self.sym_dir(source, symbol) / "m1_uncertain"
        if not d.is_dir():
            return 0
        return int(sum(len(pd.read_parquet(f, columns=["time_server"])) for f in d.glob("*.parquet")))


_EMPTY_TEMPLATE: pd.DataFrame | None = None


def empty_frame() -> pd.DataFrame:
    """空的實時 M1 表（欄位與型別齊全）。normalize 一張空表每次要約 8 毫秒，影子每輪要建上百次：
    只建一次範本，之後回傳副本（呼叫方改動不影響範本）。"""
    global _EMPTY_TEMPLATE
    if _EMPTY_TEMPLATE is None:
        _EMPTY_TEMPLATE = normalize(pd.DataFrame(columns=LIVE_COLS))
    return _EMPTY_TEMPLATE.copy()


__all__ = ["LiveStore", "LIVE_COLS", "SOURCE_RE", "WORKSTATION_RE", "dedup", "normalize", "source_id", "workstation_id",
           "atomic_write_parquet", "read_parquet_once", "empty_frame", "KEEP_DAYS"]
