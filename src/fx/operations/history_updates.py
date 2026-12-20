"""由研究服務執行的歷史訂閱。單輪一頁或一個缺口，從已發佈的 M1 續傳。"""
from __future__ import annotations

import gzip
import io
import json
import threading
import time
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from ..data import config, history_calendar, oanda, quality, store
from ..data.cot_live import _exclusive_file_lock
from ..data.history_catalog import FX_PAIRS
from ..edge.outbox import atomic_write_json
from .admission import AdmissionClosed
from .work_lease import work_lease


def _read(path):
    try:
        obj = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(obj, dict):
        raise ValueError("歷史更新設定格式錯誤")
    return obj


def linked_history_specs(data, base, *, include=()):
    """用採集清單及已保存的歷史訂閱補齊規格，保留原有品種設定。"""
    from ..bridge import collection
    try:
        live = collection.enabled_symbols(collection.mac_collection_path(data))
    except (OSError, ValueError):
        live = []
    try:
        saved = _read(Path(data) / "history_updates" / "selection.json")
    except (OSError, ValueError):
        saved = {}
    # toggle 也會儲存當時整份目錄的預設列；只有帶版本的列才代表操作員選過此品種。
    selected = (s for s, row in saved.items()
                if isinstance(row, dict) and isinstance(row.get("version"), str) and row["version"])
    specs = dict(base)
    for symbol in (*live, *selected, *include):
        if symbol not in specs and symbol in collection.CATALOG_SPECS:
            specs[symbol] = {**collection.CATALOG_SPECS[symbol], "history_only": True}
    return specs


def selection(data, symbols):
    saved = _read(Path(data) / "history_updates" / "selection.json")
    return _selected_rows(saved, symbols)


def _selected_rows(saved, symbols):
    result = {}
    for symbol, spec in symbols.items():
        row = saved.get(symbol, {"enabled": not spec.get("history_only"), "version": ""})
        if not isinstance(row, dict) or type(row.get("enabled")) is not bool or not isinstance(row.get("version"), str):
            raise ValueError("歷史更新設定格式錯誤")
        result[symbol] = row
    return result


def _validated(frame):
    if frame.empty:
        return frame
    ok = np.isfinite(frame[store.PRICE_COLS]).all(axis=1) & (frame[store.PRICE_COLS] > 0).all(axis=1)
    for side in ("bid", "ask"):
        low, high = frame[side + "_low"], frame[side + "_high"]
        for field in ("_open", "_close"):
            ok &= frame[side + field].between(low, high)
    for field in ("open", "high", "low", "close"):
        ok &= frame["ask_" + field] >= frame["bid_" + field]
    if not ok.all() or frame.time.duplicated().any() or not frame.time.eq(frame.time.dt.floor("min")).all():
        raise ValueError("回傳資料包含不合格的分鐘")
    return frame


def publish(data, symbol, spec, token, frame):
    # 下載時不鎖操作按鈕。發佈前再驗一次版本，移下又移上也不可寫入舊請求。
    with _exclusive_file_lock(Path(data) / "history_updates" / ".selection.lock"):
        row = selection(data, {symbol: spec})[symbol]
        if not row["enabled"] or row["version"] != token:
            return 0
        return store.append_missing(data, symbol, _validated(frame))


def public_fxcm(symbol, grid):
    """FXCM 公開外匯週檔沒有 volume。只在指定的缺失分鐘採用完整 bid/ask，量保留未知。"""
    if symbol not in FX_PAIRS or not len(grid):
        return pd.DataFrame(columns=store.M1_COLS)
    parts = []
    grouped: dict[tuple[int, int], list[pd.Timestamp]] = {}
    for t in grid:
        grouped.setdefault((t.year, int(t.strftime("%U"))), []).append(t)
    for (year, week), times in sorted(grouped.items()):
        week_grid = pd.DatetimeIndex(sorted(times))
        for number in dict.fromkeys([max(week, 1), week + 1]):
            if number > 53:
                continue
            url = f"https://candledata.fxcorporate.com/m1/{symbol}/{year}/{number}.csv.gz"
            r = requests.get(url, timeout=10)
            if r.status_code == 404:
                continue
            r.raise_for_status()
            with gzip.GzipFile(fileobj=io.BytesIO(r.content)) as gz:
                raw = pd.read_csv(io.BytesIO(gz.read(4_000_000)))
            raw["time"] = pd.to_datetime(raw["DateTime"], format="%m/%d/%Y %H:%M:%S.%f", utc=True)
            if raw.empty or raw.time.max() < week_grid[0] or raw.time.min() > week_grid[-1]:
                continue
            part = raw[raw.time.isin(week_grid)].copy()
            if not part.empty:
                part = part.rename(columns={"".join(x.title() for x in c.split("_")): c for c in store.PRICE_COLS})
                part["volume"], part["source"] = np.nan, "fxcm-public"
                parts.append(store.normalize(part))
            if raw.time.max() >= week_grid[-1]:
                break
    if not parts:
        return pd.DataFrame(columns=store.M1_COLS)
    return _validated(pd.concat(parts, ignore_index=True).drop_duplicates("time"))


def gap_frame(client, symbol, spec, item, *, fallback=public_fxcm):
    """只接受重檢後的缺口。即使供應商回傳較長的頁也不取區間外的資料。"""
    start, end = pd.Timestamp(item["start"]), pd.Timestamp(item["end"])
    end = min(end, start + pd.Timedelta(minutes=3999), pd.Timestamp.now(tz="UTC").floor("min") - oanda.ONE_MIN)
    grid = pd.date_range(start, end, freq="min")
    cal = history_calendar.load()
    expected = np.where(grid < history_calendar.CUTOVER, "FXCM", "OANDA")
    allowed = quality.open_mask(grid, spec["session"])
    for provider in ("FXCM", "OANDA"):
        allowed &= (expected != provider) | (cal.mask(grid, symbol, provider) == 0)
    grid = grid[allowed]
    if not len(grid):
        return pd.DataFrame(columns=store.M1_COLS), grid
    payload = client.candles(spec["oanda_instrument"], grid[0], int((grid[-1] - grid[0]) // oanda.ONE_MIN) + 1)
    if payload.get("instrument", spec["oanda_instrument"]) != spec["oanda_instrument"]:
        raise ValueError("來源品種不符")
    quotes = oanda.parse_candles(payload)
    selected = quotes.loc[quotes.time.isin(grid)].copy()
    if len(selected):
        selected.loc[selected.time < history_calendar.CUTOVER, "source"] = "oanda-gap"
        _validated(selected)
    left = grid[(grid < history_calendar.CUTOVER) & ~grid.isin(selected.time)]
    if symbol in FX_PAIRS and len(left):
        other = fallback(symbol, left)
        other = other[other.time.isin(left)]
        if not other.empty:
            selected = pd.concat([selected, other], ignore_index=True) if len(selected) else other
    return selected.sort_values("time"), grid


class HistoryUpdates:
    def __init__(self, console):
        self.console = console
        self.data = Path(console.app.data_dir)
        self.root = self.data / "history_updates"
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.last_ok = 0
        self.last_error = 0
        self.auth_failed = False
        self.states = {}
        self.due = {}
        self.plans = {}
        self.pages_since_check = 0
        self.retry = {}
        self.client = None

    @property
    def symbols(self):
        return self.console.history_symbols

    def toggle(self, symbol, enabled):
        symbols = self.symbols
        if (not isinstance(symbol, str) or symbol not in symbols or type(enabled) is not bool
                or not symbols[symbol].get("oanda_instrument")):
            raise ValueError("請選擇可更新的歷史品種")
        path = self.root / "selection.json"
        with _exclusive_file_lock(self.root / ".selection.lock"):
            saved = _read(path)
            rows = _selected_rows(saved, symbols)
            if enabled != rows[symbol]["enabled"]:
                rows[symbol] = {"enabled": enabled, "version": uuid.uuid4().hex}
                atomic_write_json(path, {**saved, **rows})
                self.states.pop(symbol, None)
        self.wake.set()
        return {"symbol": symbol, "enabled": enabled}

    def _heartbeat(self):
        latest = max(self.last_ok, self.last_error)
        status = "unknown"
        if latest and time.monotonic() - latest < 300:
            status = "normal" if self.last_ok > self.last_error else "error"
        atomic_write_json(self.root / "status.json", {
            "at": time.time(), "running": not self.stop.is_set(), "states": self.states,
            "oanda": status, "quality": self.console.quality.state,
            "oanda_auth_failed": status == "error" and self.auth_failed,
        })

    def snapshot(self, *, symbols=None):
        symbols = self.symbols if symbols is None else symbols
        rows = selection(self.data, symbols)
        status = _read(self.root / "status.json")
        running = bool(status.get("running")) and 0 <= time.time() - status["at"] < 150
        states = status.get("states", {}) if running else {}
        result = {}
        for symbol, row in rows.items():
            active = row["enabled"]
            state = states.get(symbol, {})
            if state.get("version") != row["version"]:
                state = {}
            attempts = _read(self.root / "repairs" / f"{symbol}.json")
            result[symbol] = {"enabled": active, "state": state.get("state", "queued") if active else "offline",
                              "can_update": bool(symbols[symbol].get("oanda_instrument")),
                              "repairs": list(attempts.values())}
        return {"symbols": result, "running": running, "oanda": status["oanda"] if running else "unknown",
                "oanda_auth_failed": running and status.get("oanda_auth_failed") is True,
                "quality": status.get("quality") if running else None}

    def start(self, gate):
        self.thread = threading.Thread(target=self._run, args=(gate,), daemon=True, name="history-updates")
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread and self.thread.ident is not None:
            self.thread.join(timeout=12)
            self._heartbeat()

    def _plan(self):
        q = self.console.quality
        report = q.status()
        if report["state"] == "running":
            return False
        if report["stale"] or not report.get("result"):
            if report["state"] != "failed":
                q.trigger()
            elif time.monotonic() >= self.retry.get("quality", 0):
                self.retry["quality"] = time.monotonic() + 300
                q.trigger()
            else:
                self.plans = {}
                return True
            return False
        self.plans = {sym: [i for i in row["issues"] if i["kind"] == "gap"]
                      for sym, row in report["result"]["symbols"].items()}
        return True

    def _pending(self, symbol, now):
        # 回補後缺口可能縮短、分裂，甚至小於偵測門檻。沿用原範圍重試，
        # 一天內只查一次。較長的缺口先切成互不重疊的單頁。
        records = _read(self.root / "repairs" / f"{symbol}.json")
        covered = []
        later = []
        cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)
        for row in records.values():
            a, b = pd.Timestamp(row["start"]), pd.Timestamp(row["end"])
            covered.append((a, b))
            if row["remaining"] and pd.Timestamp(row["checked"]) <= cutoff:
                later.append({"start": row["start"], "end": row["end"]})
        def ready(a, b):
            item = {"start": a.isoformat(), "end": min(b, a + 3999 * oanda.ONE_MIN).isoformat()}
            if self.retry.get((symbol, item["start"], item["end"]), 0) <= now:
                return item
        covered.sort()
        for issue in self.plans.get(symbol, []):
            a, b = pd.Timestamp(issue["start"]), pd.Timestamp(issue["end"])
            for left, right in covered:
                if right < a:
                    continue
                if left > b:
                    break
                if a < left and (item := ready(a, left - oanda.ONE_MIN)):
                    return item
                a = max(a, right + oanda.ONE_MIN)
            if a <= b and (item := ready(a, b)):
                return item
        for row in later:
            if item := ready(pd.Timestamp(row["start"]), pd.Timestamp(row["end"])):
                return item
        return None

    def _repair(self, client, symbol, spec, token, item):
        path = self.root / "repairs" / f"{symbol}.json"
        records = _read(path)
        frame, grid = gap_frame(client, symbol, spec, item)
        if self.stop.is_set():
            return 0
        n = publish(self.data, symbol, spec, token, frame)
        if selection(self.data, self.symbols)[symbol]["version"] != token:
            return 0
        if len(grid):
            actual = store.read_m1(self.data, symbol, sorted(set(grid.year)), columns=["time"])
            missing = int((~grid.isin(actual.time)).sum())
            key = grid[0].isoformat() + "/" + grid[-1].isoformat()
            records[key] = {"start": grid[0].isoformat(), "end": grid[-1].isoformat(), "remaining": missing,
                            "added": n + records.get(key, {}).get("added", 0),
                            "sources": sorted(set(frame.source) | set(records.get(key, {}).get("sources", []))),
                            "checked": pd.Timestamp.now(tz="UTC").isoformat()}
            atomic_write_json(path, records)
        return n

    def step(self, client, symbol, row, item=None):
        spec, token = self.symbols[symbol], row["version"]
        if not row["enabled"]:
            return False, 0
        self.states[symbol] = {"state": "repairing" if item else "syncing", "version": token}
        if self.thread:
            self._heartbeat()
        if item:
            n = self._repair(client, symbol, spec, token, item)
            more = False
        else:
            st = self.console.settings["oanda"]
            result = oanda.fetch_symbol(client, symbol, spec, self.data, st["start"],
                page_size=st.get("page_size", 5000), max_pages=1, log=lambda *_: None,
                publish=lambda frame: 0 if self.stop.is_set() else publish(self.data, symbol, spec, token, frame))
            more, n = result["more"], result["rows_written"]
            self.last_ok = time.monotonic()
        self.states[symbol] = {"state": "backfill" if more else "watching", "version": token}
        return more, n

    def _run(self, gate):
        # 寫入與一鍵拉取共用准入及互斥租約。分頁之間釋放，讓其他操作先行。
        while not self.stop.is_set():
            self.wake.clear()
            delay = 5
            try:
                with gate.work_lease("history-updates"), work_lease(self.console.git_root) as acquired:
                    if acquired:
                        delay = self._tick()
            except AdmissionClosed:
                pass
            except Exception as exc:
                # 錯誤正文可能含外部資料，僅記錯誤類型。
                import logging
                logging.getLogger(__name__).warning("歷史更新稍後重試 %s", type(exc).__name__)
                delay = 60
            try:
                self._heartbeat()
            except OSError:
                pass
            self.wake.wait(delay)

    def _tick(self):
        symbols = self.symbols
        rows = selection(self.data, symbols)
        active = [s for s, r in rows.items() if r["enabled"] and symbols[s].get("oanda_instrument")]
        if not active:
            self._plan()
            return 60
        now = time.monotonic()
        keys = {s: (s, rows[s]["version"]) for s in active}
        due = sorted(active, key=lambda s: self.due.get(keys[s], 0))
        item = None
        if self.console.quality.state == "running":
            return 3
        if self.pages_since_check >= len(active):
            if not self._plan():
                return 4
            self.pages_since_check = 0
        if self.due.get(keys[due[0]], 0) <= now:
            symbol = due[0]
        else:
            if not self._plan():
                return 5
            for symbol in active:
                item = self._pending(symbol, now)
                if item:
                    break
            if not item:
                return max(2, min(30, self.due[keys[due[0]]] - now))
        try:
            if self.client is None:
                st = self.console.settings["oanda"]
                self.client = oanda.Client(st["base_url"], config.oanda_key(), timeout=10, retries=0)
            more, _ = self.step(self.client, symbol, rows[symbol], item)
        except Exception as exc:
            self.states[symbol] = {"state": "retry", "version": rows[symbol]["version"]}
            if not item or isinstance(exc, oanda.OandaAuthError):
                self.last_error = time.monotonic()
                self.auth_failed = isinstance(exc, oanda.OandaAuthError)
                if self.auth_failed:
                    # 下輪重新讀取本機設定，換好金鑰即可沿用原排程。狀態檔不存任何回應正文。
                    self.client = None
            if not item:
                self.due[keys[symbol]] = now + 90
            else:
                self.retry[symbol, item["start"], item["end"]] = now + 300
            return 5
        if item:
            self.retry[symbol, item["start"], item["end"]] = now + 86400
        else:
            self.pages_since_check += 1
            # 追平後在下一分鐘收盤後依次更新，避免啟動時刻決定固定的顯示落差。
            self.due[keys[symbol]] = time.monotonic() + (12 if more else 62 - time.time() % 60)
        return 4
