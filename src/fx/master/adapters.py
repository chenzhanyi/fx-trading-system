"""下游接入：影子 runner 與 fx-next lane 不改一行，只在建構處包一層。

- MasterLiveStore：serve.<品種> 為 true 且讀的是 serve_as_source ⟹ 回傳主 K 線的 bar 行；
  否則原樣轉發舊路徑（ContinuousLiveStore）。route_for 回 None ⟹ runner 走單一來源分支。
- MasterBrokerEmpty：服務中的品種回傳主 K 線的 empty 區間；否則原樣轉發 BrokerEmpty。
- build_in_readers：讀之前順手推進主 K 線（有鎖、非阻塞、節流；落後超過 4 天不補）。任何建造錯誤
  只寫進主 K 線狀態檔與 stderr，絕不讓讀者失敗。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd

from ..bridge.collection import merged_symbols
from .builder import MasterBuilder, receiver_heartbeats
from .policy import LiveCollectionPolicy, load_policy, master_dir
from .store import MasterStore

READER_CATCHUP = pd.Timedelta(days=4)   # 須跨過週末（週五收盤→週日開盤 > 2 天）與長假；補 4 天約 3 秒
EMPTY_WINDOW = pd.Timedelta(days=14)


def served_sources(policy: dict) -> set[str]:
    """回傳可用主 K 線替代讀取的來源代號集合（舊單數 serve_as_source ＋ 可選別名清單 serve_as_sources）。"""
    return {policy["serve_as_source"], *(policy.get("serve_as_sources") or ())}


def _serves(policy, source, symbol):
    return bool(policy.get("serve", {}).get(symbol)) and source in served_sources(policy)


class MasterLiveStore:
    def __init__(self, inner, store: MasterStore, policy: dict, builder: MasterBuilder | None = None,
                 *, collection=None):
        self.inner = inner
        self.store = store
        self._policy = policy
        self._builder = builder
        self._collection = collection

    @property
    def policy(self):
        return self._collection.current() if self._collection is not None else self._policy

    def _snapshot(self):
        policy = self.policy
        builder = self._builder
        if builder is not None and self._collection is not None:
            builder = builder.with_policy(policy)
            self._builder = builder
        return policy, builder

    @property
    def builder(self):
        return self._snapshot()[1]

    def served(self, source: str, symbol: str) -> bool:
        return _serves(self.policy, source, symbol)

    def _build(self, symbol: str, snapshot=None):
        policy, builder = self._snapshot() if snapshot is None else snapshot
        if builder is None or symbol not in policy["symbols"]:
            return
        try:
            builder.advance(symbol, max_catchup=READER_CATCHUP, min_interval_s=2.0, blocking=False)
        except Exception as exc:  # 建造失敗不影響讀者；serve 中的品種會因為主 K 線不前進而轉為 stale
            print(f"主 K 線 {symbol} 推進失敗：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    def read(self, source: str, symbol: str, start=None, end=None, now=None, **kwargs):
        snapshot = self._snapshot()
        policy, _ = snapshot
        if policy.get("build_in_readers"):
            self._build(symbol, snapshot)
        if not _serves(policy, source, symbol):
            if now is not None:
                kwargs["now"] = now
            return self.inner.read(source, symbol, start=start, end=end, **kwargs)
        bars = self.store.read(symbol, start=start, end=end, kinds=("bar",))
        return bars.drop(columns=["kind", "master_chain"]).reset_index(drop=True)

    def route_for(self, symbol: str):
        if self.policy.get("serve", {}).get(symbol):
            return None
        return self.inner.route_for(symbol) if hasattr(self.inner, "route_for") else None

    def sources_for(self, source: str, symbol: str):
        if self.served(source, symbol):
            return (source,)
        return self.inner.sources_for(source, symbol) if hasattr(self.inner, "sources_for") else (source,)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class MasterBrokerEmpty:
    def __init__(self, inner, store: MasterStore, policy: dict, *, collection=None):
        self.inner = inner
        self.store = store
        self._policy = policy
        self._collection = collection

    @property
    def policy(self):
        return self._collection.current() if self._collection is not None else self._policy

    def _served(self, source, symbol):
        return _serves(self.policy, source, symbol)

    def ranges(self, source: str, symbol: str):
        if self._served(source, symbol):
            try:
                return self.store.empty_ranges(symbol, since=pd.Timestamp.now(tz="UTC") - EMPTY_WINDOW)
            except Exception:
                return None   # fail closed：缺口一律視為未確認
        return self.inner.ranges(source, symbol)

    def ranges_for_sources(self, sources, symbol: str):
        sources = tuple(sources)
        if len(sources) == 1 and self._served(sources[0], symbol):
            return self.ranges(sources[0], symbol)
        return self.inner.ranges_for_sources(sources, symbol)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def wrap(live_store, broker_empty, raw_live, symbols, *, settings=None, policy_path=None, data_dir=None):
    """影子／fx-next 建構處呼叫。設定檔不存在或讀不了 ⟹ 原樣返回（不影響舊路徑）。"""
    try:
        policy = load_policy(policy_path)
    except FileNotFoundError:
        return live_store, broker_empty
    collection = None
    if policy_path is None and not os.environ.get("FX_MASTER_POLICY"):
        state_file = getattr(broker_empty, "path", None)
        collection = LiveCollectionPolicy(policy, data_dir, state_file=state_file, settings=settings)
        policy = collection.current()
        if set(policy.get("symbols") or ()) - set(symbols):
            symbols = merged_symbols(symbols)
    if not policy.get("build_in_readers") and not any(policy.get("serve", {}).values()):
        return live_store, broker_empty
    store = MasterStore(master_dir(settings))
    builder = None
    if policy.get("build_in_readers"):
        base = broker_empty
        empty = (lambda source, symbol: base.ranges(source, symbol)) if base is not None else None
        path = getattr(base, "path", None)
        builder = MasterBuilder(raw_live, store, symbols, policy, empty_ranges=empty,
                                heartbeats=receiver_heartbeats(path) if path is not None else None)
    wrapped_empty = (MasterBrokerEmpty(broker_empty, store, policy, collection=collection)
                     if broker_empty is not None else None)
    return MasterLiveStore(live_store, store, policy, builder, collection=collection), wrapped_empty
