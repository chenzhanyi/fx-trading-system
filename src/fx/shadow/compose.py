"""影子行情組裝（Mac `fx shadow run` 與工作站 `python -m fx.edge shadow` 共用；設計 §10.2）。

LiveStore(live_dir) → ContinuousLiveStore(routes) → 主 K 線包裝（master.adapters.wrap）→ BrokerEmpty(state_file)；
closures、delay_s、增量選項都讀同一份 settings。開盤點差樣本閘門（GapSpreadReleaseGate／GapReplayRelease）
是 Mac 上一次性的歷史修補，不在這裡組（Mac 端照舊在 cli 裡另建）。

本模組頂層只 import 標準庫：工作站（Windows、可能沒有 config/settings.yaml）import 它不碰 fcntl、
也不觸發 fx.shadow.feed 在 import 時讀 settings 的那一步；真正的組裝在 build_feed 裡才 import。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Feed:
    live: object                    # 交給 Pipeline 的行情（主 K 線包裝 ∘ ContinuousLiveStore）
    broker_empty: object            # 交給 Pipeline 的券商無報價區間（主 K 線包裝 ∘ BrokerEmpty）
    raw_live: object                # 原始 LiveStore（Mac 的點差樣本閘門要用）
    symbols: dict
    routes: dict
    closures: dict
    delay_s: float
    incremental_bars: bool
    incremental_bars_audit_every: int

    def pipeline_kwargs(self) -> dict:
        """Pipeline(journal, feed.live, **feed.pipeline_kwargs(), host=…, targets=…) 用的共同參數。"""
        return {"closures": self.closures, "delay_s": self.delay_s, "broker_empty": self.broker_empty,
                "incremental_bars": self.incremental_bars,
                "incremental_bars_audit_every": self.incremental_bars_audit_every}


def with_master_dir(settings: dict, master_root: Path | None) -> dict:
    """把主 K 線庫指到 master_root（工作站：<edge root>/master）。None ⟹ 原樣（Mac：data/master）。

    master.policy.master_dir 的優先序是 FX_MASTER_DIR > settings.master.dir > data/master。"""
    if master_root is None:
        return settings
    return {**settings, "master": {**(settings.get("master") or {}), "dir": str(master_root)}}


def build_feed(settings: dict, live_dir: Path, state_file: Path, *, symbols: dict | None = None,
               routes: dict | None = None, master_root: Path | None = None,
               policy_path: Path | None = None) -> Feed:
    """逐項照搬 fx.shadow.cli `run` 分支的組裝（順序與驗證相同）。"""
    from ..bridge.collection import merged_symbols
    from ..bridge.livestore import LiveStore
    from ..data import config
    from ..master.adapters import wrap as wrap_master
    from .execution import incremental_options
    from .feed import ContinuousLiveStore, load_routes
    from .runner import BrokerEmpty, load_closures

    shadow = settings.get("shadow") or {}
    incremental_bars, incremental_bars_audit_every = incremental_options(shadow)
    closures = load_closures(shadow.get("closures", []))
    delay_s = float((settings.get("bridge") or {}).get("live_max_delay_s", 180))
    if not math.isfinite(delay_s) or delay_s < 0:
        raise ValueError("bridge.live_max_delay_s 須為非負數")
    routes = load_routes() if routes is None else routes
    raw_live = LiveStore(Path(live_dir))
    symbols = config.symbols() if symbols is None else symbols
    live_store = ContinuousLiveStore(raw_live, symbols, routes)
    # 主 K 線（config/master_bars.yaml）：serve 全為 false 時讀取逐字走舊路徑；
    # build_in_readers 時順手推進主 K 線（只寫主 K 線庫，不動帳本）。
    live_store, broker_empty = wrap_master(live_store, BrokerEmpty(Path(state_file)), raw_live, symbols,
                                           settings=with_master_dir(settings, master_root),
                                           policy_path=policy_path)
    if hasattr(live_store, "policy") and (set(live_store.policy.get("symbols") or ()) - set(symbols)):
        symbols = merged_symbols(symbols)
        if hasattr(live_store, "inner") and hasattr(live_store.inner, "symbols"):
            live_store.inner.symbols = symbols
    return Feed(live=live_store, broker_empty=broker_empty, raw_live=raw_live, symbols=symbols, routes=routes,
                closures=closures, delay_s=delay_s, incremental_bars=incremental_bars,
                incremental_bars_audit_every=incremental_bars_audit_every)
