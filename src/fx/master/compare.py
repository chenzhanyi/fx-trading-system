"""對照：主 K 線 vs 現有 failover 讀法；影子管道「舊路徑實際收下的 K 線」vs「主 K 線」的帳本。全部唯讀。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

from ..bridge.livestore import LiveStore
from ..data.quality import open_mask
from .store import MasterStore


def _utc(value):
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _q(series, qs=(0.5, 0.9, 0.99, 1.0)):
    series = pd.Series(series).dropna()
    if series.empty:
        return None
    return {f"p{int(q * 100)}": round(float(series.quantile(q)), 2) for q in qs}


def _mid_close(frame):
    return (pd.to_numeric(frame["bid_close"], errors="coerce") + pd.to_numeric(frame["ask_close"], errors="coerce")) / 2


def compare_feeds(live: LiveStore, store: MasterStore, symbols: dict, routes: dict, broker_empty,
                  start, end, symbol_list) -> dict:
    """逐分鐘比對。failover 用「事後全知」讀法（now=None，舊路徑的最好情況），再用 runner._admit 的
    「兩源都確認才跳過」規則找出舊路徑第一個卡住的分鐘。"""
    from ..shadow.feed import ContinuousLiveStore
    from ..shadow.runner import _admit

    start, end = _utc(start), _utc(end)
    report = {"window": [start.isoformat(), end.isoformat()], "symbols": {}}
    feed = ContinuousLiveStore(live, symbols, routes)
    for symbol in symbol_list:
        route = routes[symbol]
        primary = route["primary"]
        master = store.read(symbol, start=start, end=end, kinds=None)
        failover = feed.read(primary, symbol, start=start, end=end, now=None)
        fo_valid = failover.loc[np.isfinite(failover[[f"{s}_{f}" for s in ("bid", "ask")
                                                      for f in ("open", "high", "low", "close")]]
                                            .apply(pd.to_numeric, errors="coerce").to_numpy(float)).all(axis=1)]
        session = symbols[symbol]["session"]
        minutes = pd.date_range(start, end, freq="min", inclusive="left")
        expected = pd.Series(open_mask(minutes, session), index=minutes)

        # 舊路徑：failover 視圖 + 兩源交集確認（現行規則）。
        sources = feed.sources_for(primary, symbol)
        invalid_times = failover.loc[~failover["time"].isin(fo_valid["time"]), "time"]
        _, old_gap, old_skips = _admit(fo_valid, start, session, (), (lambda: broker_empty.ranges_for_sources(
            sources, symbol)), blocked=invalid_times)
        bars = master.loc[master["kind"] == "bar"]
        frontier = master["time"].max() if len(master) else None
        m = bars.set_index("time")
        f = fo_valid.set_index("time")
        common = m.index.intersection(f.index)
        same_source = (m.loc[common, "source"] == f.loc[common, "source"])
        diff_mid = ((_mid_close(m.loc[common]) - _mid_close(f.loc[common])).abs()
                    / float(symbols[symbol]["pip_size"]))
        same_source_price_diff = diff_mid[same_source & (diff_mid > 1e-9)]
        estimated = bars.loc[bars["ask_provenance"] == "master_estimated"]
        only_master = m.index.difference(f.index)
        only_failover = f.index.difference(m.index)
        if frontier is not None:
            only_failover = only_failover[only_failover <= frontier]
        empties = master.loc[master["kind"] == "empty"]
        latency = ((bars["master_decided_at"] - bars["time"]).dt.total_seconds() - 60)
        spreads = ((pd.to_numeric(bars["ask_close"]) - pd.to_numeric(bars["bid_close"]))
                   / pd.to_numeric(bars["point"]))
        report["symbols"][symbol] = {
            "expected_minutes": int(expected.sum()),
            "master": {
                "rows": len(master), "frontier": None if frontier is None else frontier.isoformat(),
                "bars_by_source": bars["source"].value_counts().to_dict(),
                "basis": master["master_basis"].value_counts().to_dict(),
                "estimated_ask_bars": len(estimated),
                "estimated_rules": estimated["ask_rule"].value_counts().to_dict(),
                "estimated_spread_pts": _q(pd.to_numeric(estimated["ask_spread_pts"])),
                "empty_minutes": len(empties),
                "empty_basis": empties["master_basis"].value_counts().to_dict(),
                "publish_latency_s": _q(latency),
                "spread_pts_by_source": {src: _q(spreads[bars["source"] == src], (0.5, 0.95, 0.99))
                                         for src in bars["source"].dropna().unique()},
            },
            "failover": {
                "valid_bars": len(fo_valid), "invalid_rows": int(len(invalid_times)),
                "bars_by_source": fo_valid["source"].value_counts().to_dict(),
                "old_path_first_block": None if old_gap is None else old_gap.isoformat(),
                "old_path_skipped_minutes": int(sum(row["minutes"] for row in old_skips)),
            },
            "agreement": {
                "common_minutes": len(common),
                "same_source": int(same_source.sum()),
                "different_source": int((~same_source).sum()),
                "different_source_examples": [t.isoformat() for t in common[~same_source.to_numpy()][:10]],
                "different_source_mid_diff_pips": _q(diff_mid[~same_source]),
                "same_source_price_mismatch": int(len(same_source_price_diff)),
                "only_master_bar": len(only_master),
                "only_master_bar_by_basis": m.loc[only_master, "master_basis"].value_counts().to_dict(),
                "only_failover_bar": len(only_failover),
                "only_failover_examples": [t.isoformat() for t in only_failover[:10]],
                "only_failover_master_kind": master.set_index("time").reindex(only_failover)["kind"]
                .fillna("unpublished").value_counts().to_dict(),
            },
        }
    return report


def _master_market(store: MasterStore, symbol: str, start, end):
    from ..shadow.execution import BAR_COLUMNS
    bars = store.read(symbol, start=start, end=end, kinds=("bar",)).rename(columns={"ticks": "volume"})
    for column in BAR_COLUMNS:
        if column not in bars:
            bars[column] = None
    return bars[list(BAR_COLUMNS)]


def shadow_parity(journal_dir: Path, store: MasterStore, switch_at) -> dict:
    """把同一個影子策略分別餵「舊路徑實際收下的 K 線」與「switch_at 起改用主 K 線」，比較帳本。"""
    from ..shadow.journal import Journal, encode
    from ..shadow.runner import _new_execution

    switch_at = _utc(switch_at)
    journal = Journal(Path(journal_dir))
    saved = journal.read_snapshot(limit=-1, replay=True)
    config = {k: v for k, v in saved["config"].items()
              if k not in ("incremental_bars", "incremental_bars_audit_every", "incremental_bars_audit_rounds")}
    old_market = saved["market"]
    started = time.perf_counter()
    old_exec = _new_execution(journal, config)
    old_exec.advance(old_market)
    old = old_exec.ledgers()
    reproduces = all(encode(old[k]) == encode(saved[k]) for k in ("trades", "orders", "rejects"))
    prefix = old_market.loc[old_market["time"] < switch_at]
    master = _master_market(store, config["symbol"], switch_at, None)
    new_market = pd.concat([prefix, master], ignore_index=True)
    new_exec = _new_execution(journal, config)
    new_exec.advance(new_market)
    new = new_exec.ledgers()
    old_end = old_market["time"].max()
    old_trades = [t for t in old["trades"]]
    new_trades = [t for t in new["trades"]]

    def entry(t):
        return pd.Timestamp(t.get("entry_time")) if t.get("entry_time") else None

    old_window = [t for t in old_trades if entry(t) is not None and entry(t) >= switch_at]
    new_common = [t for t in new_trades if entry(t) is not None and switch_at <= entry(t) <= old_end]
    new_after = [t for t in new_trades if entry(t) is not None and entry(t) > old_end]
    fields = ("entry_time", "direction", "entry_price", "entry_spread_pips", "exit_time", "exit_price", "lots",
              "pnl_usd", "exit_reason")

    def brief(t):
        return {k: t.get(k) for k in fields if k in t}

    def key(t):
        return str(pd.Timestamp(t["entry_time"]))

    old_by = {key(t): t for t in old_window}
    new_by = {key(t): t for t in new_common}
    same_keys = sorted(set(old_by) & set(new_by))
    identical = [k for k in same_keys if encode(brief(old_by[k])) == encode(brief(new_by[k]))]
    changed = [k for k in same_keys if k not in identical]
    bars_common = old_market.loc[old_market["time"] >= switch_at].set_index("time")
    m = master.set_index("time")
    idx = bars_common.index.intersection(m.index)
    price_cols = ["bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_high", "ask_low", "ask_close"]
    differing = (bars_common.loc[idx, price_cols].astype(float).to_numpy()
                 != m.loc[idx, price_cols].astype(float).to_numpy()).any(axis=1)
    diff_idx = idx[differing]
    pairs = pd.DataFrame({"old": bars_common.loc[diff_idx, "source"].astype(str).to_numpy(),
                          "new": m.loc[diff_idx, "source"].astype(str).to_numpy(),
                          "new_basis": store.read(config["symbol"], start=switch_at, kinds=("bar",))
                          .set_index("time").loc[diff_idx, "master_basis"].astype(str).to_numpy()})
    diff_kinds = {f"{a}→{b}（{c}）": int(n) for (a, b, c), n in pairs.value_counts().items()}
    return {
        "pipeline": config.get("id") or Path(journal_dir).name, "symbol": config["symbol"],
        "switch_at": switch_at.isoformat(), "old_market_end": old_end.isoformat(),
        "new_market_end": None if master.empty else master["time"].max().isoformat(),
        "old_replay_reproduces_journal": reproduces,
        "bars_after_switch": {"old": int((old_market["time"] >= switch_at).sum()), "new": len(master),
                              "common": len(idx), "common_price_differs": int(differing.sum()),
                              "price_differs_by_source": diff_kinds,
                              "price_differs_examples": [t.isoformat() for t in diff_idx[:8]],
                              "old_only": int(len(bars_common.index.difference(m.index))),
                              "new_only_within_old_span": int(((m.index <= old_end)
                                                               & ~m.index.isin(bars_common.index)).sum())},
        "trades": {"old_in_window": len(old_window), "new_in_same_span": len(new_common),
                   "same_entry_identical": len(identical), "same_entry_changed": changed,
                   "old_only": sorted(set(old_by) - set(new_by)), "new_only": sorted(set(new_by) - set(old_by)),
                   "changed_examples": [{"old": brief(old_by[k]), "new": brief(new_by[k])} for k in changed[:3]],
                   "new_after_old_stall": len(new_after),
                   "new_after_examples": [brief(t) for t in new_after[:5]]},
        "orders": {"old": len(old["orders"]), "new": len(new["orders"])},
        "rejects": {"old": len(old["rejects"]), "new": len(new["rejects"])},
        "elapsed_s": round(time.perf_counter() - started, 1),
    }
