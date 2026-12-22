"""控制台唯讀 M1。正式檔、已裁定主 K、實收 K 依序取整根，不回寫或推進主 K。"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import numpy as np
import pandas as pd

from ..bridge.collection import CATALOG_SPECS
from ..bridge.livestore import LiveStore, SYMBOL_RE
from ..data import config, store
from ..master.core import BID, SourceTape
from ..master.policy import expand_policy_symbols, load_policy, master_dir
from ..master.store import MasterStore
from .device_links import quote_source_key, simulated_source

_LOG = logging.getLogger(__name__)
_DAY = pd.Timedelta(days=1)
_MINUTE = pd.Timedelta(minutes=1)
_COLUMNS = ["time", *BID, "source"]


def _source_info(console):
    path = getattr(console, "bridge_state", None)
    if not path or not Path(path).is_file():
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8")).get("sources") or {}


def _workstations(settings, policy, available, sources):
    grouped = {}
    for sid in available:
        info = sources.get(sid, {})
        key = quote_source_key(settings, sid, info)
        if key and not simulated_source(sid, info):
            grouped.setdefault(key, []).append(sid)
    for key in dict.fromkeys([*policy["priority"], *sorted(grouped)]):
        for sid in sorted(grouped.get(key, ())):
            yield sid, key


def _received(frame, now):
    return (~frame["backfill"] & frame.ask_rule.eq("live_avg") & frame.recv_time.le(now)
            & frame.recv_time.notna())


def _raw(frame, source, key, symbol, policy, spec, now):
    limits = {"pip_size": spec.get("pip_size"),
              "max_spread_pips": policy["cross_check"]["max_spread_pips"].get(symbol),
              "digits": policy.get("source_digits", {}).get(key, {}).get(symbol)}
    tape = SourceTape(source, frame, alive_lookback_ns=0, limits=limits)
    rows = tape.frame
    valid = (_received(rows, now) & rows.offset_from.eq("bar")
             & (tape.kind > 0) & (tape.reject == ""))
    return rows.loc[valid].assign(source=source)


def history_bars(console, symbol: str, *, end=None, now=None) -> dict:
    symbols = console.history_symbols
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or symbol not in symbols:
        raise ValueError("未知歷史品種")
    spec = symbols[symbol]
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.to_datetime(now, utc=True)
    stop = now.floor("min")
    if end is not None:
        stop = min(stop, pd.Timestamp(end, unit="s", tz="UTC"))
    start = stop - (_DAY if end is not None else 7 * _DAY)
    data = Path(console.app.data_dir)
    settings = console.settings or {}
    frames = []
    partial = False
    suspect_times = []

    def collect(rows, provisional):
        if rows.empty:
            return rows.time
        prices = rows[list(BID)].astype(float)
        valid = (rows.time.ge(start) & rows.time.lt(stop) & rows.time.eq(rows.time.dt.floor("min"))
                 & np.isfinite(prices).all(axis=1) & prices.bid_low.gt(0)
                 & prices.bid_low.le(prices[["bid_open", "bid_close"]].min(axis=1))
                 & prices.bid_high.ge(prices[["bid_open", "bid_close"]].max(axis=1))
                 & rows.source.notna() & rows.source.ne(""))
        suspect_times.append(rows.loc[~valid | rows.time.duplicated(), "time"].max())
        frames.append(rows.loc[valid, _COLUMNS].assign(provisional=provisional))
        return frames[-1].time

    filters = [("time", ">=", start), ("time", "<", stop)]
    for path in store.m1_files(data, symbol, range(start.year, stop.year + 1)):
        if len(path.stem) == 7 and not start.strftime("%Y-%m") <= path.stem <= stop.strftime("%Y-%m"):
            continue
        try:
            collect(store.merge_parts([path], columns=_COLUMNS, filters=filters), False)
        except Exception:
            partial = True
            _LOG.warning("歷史預覽無法讀取 %s", path, exc_info=True)

    try:
        policy = load_policy()
        if symbol in CATALOG_SPECS:
            policy = expand_policy_symbols(policy, [symbol])
        # 預設跟隨此控制台資料根，隔離測試目錄與其他部署。
        sources = _source_info(console)
        simulated = {sid for sid, info in sources.items() if simulated_source(sid, info)}
        covered = pd.DatetimeIndex([], tz="UTC")
        for frame in frames:
            covered = covered.union(pd.DatetimeIndex(frame.time))
        try:
            explicit = os.environ.get("FX_MASTER_DIR") or (settings.get("master") or {}).get("dir")
            use_project_master = explicit or data.resolve() == (config.ROOT / "data").resolve()
            root = master_dir(settings) if use_project_master else data / "master"
            master = MasterStore(root).read(symbol, start=start, end=stop, kinds=None)
            master = master.loc[~master.time.isin(covered)]
            if not master.empty:
                # 即使主 K 不合格，也不以同分鐘原始檔繞過已發布的裁定。
                covered = covered.union(pd.DatetimeIndex(master.time))
                master = master.loc[master.kind.eq("bar")]
                valid = (_received(master, now) & ~master.source.isin(simulated) & master.ask_provenance.eq("source")
                         & master.master_basis.ne("estimated_ask") & master.source.isin(policy["priority"])
                         & ~master.source.str.startswith("sim", na=True))
                suspect = master.master_flags.str.contains("sources_disagree|degraded_source|network_outage")
                suspect_times.append(master.loc[~valid | suspect, "time"].max())
                collect(master.loc[valid], True)
        except Exception:
            partial = True
            _LOG.warning("歷史預覽無法讀取 %s 主 K", symbol, exc_info=True)
        live = LiveStore(console.live_dir)
        for source, key in _workstations(settings, policy, live.sources(), sources):
            try:
                rows = live.read(source, symbol, start=start, end=stop)
                rows = rows.loc[~rows.time.isin(covered)]
                if not rows.empty:
                    accepted = _raw(rows, source, key, symbol, policy, spec, now)
                    suspect_times.append(rows.loc[~rows.time.isin(accepted.time), "time"].max())
                    covered = covered.union(pd.DatetimeIndex(collect(accepted, True)))
            except Exception:
                partial = True
                _LOG.warning("歷史預覽無法讀取 %s/%s", source, symbol, exc_info=True)
    except Exception:
        partial = True
        _LOG.warning("歷史預覽無法讀取 %s 工作站行情", symbol, exc_info=True)

    bars = []
    if frames:
        merged = pd.concat(frames, ignore_index=True).drop_duplicates("time").sort_values("time")
        if end is None and not merged.empty:
            stop = merged.time.iloc[-1] + _MINUTE
        window = merged.loc[merged.time >= stop - _DAY]
        for t, o, h, low, c, source, provisional in window.itertuples(index=False, name=None):
            bars.append(dict(time=int(t.timestamp()), open=float(o), high=float(h), low=float(low),
                             close=float(c), source=str(source), provisional=bool(provisional)))
    # 週末向前搜尋的天數比畫面長，較早的補發或未核實紀錄不應讓新視窗常亮警告。
    partial = partial or any(pd.notna(t) and t >= stop - _DAY for t in suspect_times)
    digits = 5 if spec.get("digits") is None else int(spec["digits"])
    return dict(symbol=symbol, digits=digits, start=int((stop - _DAY).timestamp()),
                end=int(stop.timestamp()), bars=bars, partial=partial)
