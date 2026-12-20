"""fx master build | status | verify | compare | shadow-parity"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pandas as pd


def add_args(p):
    sub = p.add_subparsers(dest="master_action", required=True)

    def paths(x):
        x.add_argument("--live-dir", help="來源 M1 目錄（預設 settings.bridge.live_dir）")
        x.add_argument("--state-file", help="接收端狀態檔（預設 settings.bridge.state_file）")
        x.add_argument("--master-dir", help="主 K 線目錄（預設 data/master；或 FX_MASTER_DIR）")
        x.add_argument("--policy", help="政策檔（預設 config/master_bars.yaml）")

    x = sub.add_parser("build", help="推進主 K 線到現在（或 --now）；--loop 持續推進")
    paths(x)
    x.add_argument("--symbol", action="append")
    x.add_argument("--now", help="決策到這個時刻為止（UTC；預設現在）")
    x.add_argument("--loop", action="store_true")
    x.add_argument("--poll-seconds", type=float, default=5.0)
    x = sub.add_parser("status", help="各品種前沿、等待原因、晚到計數")
    paths(x)
    x = sub.add_parser("verify", help="鏈式雜湊；--replay 另在暫存目錄從原始資料重建並逐行比對")
    paths(x)
    x.add_argument("--symbol", action="append")
    x.add_argument("--replay", action="store_true")
    x = sub.add_parser("compare", help="逐分鐘比對主 K 線與現有 failover 讀法")
    paths(x)
    x.add_argument("--start", required=True)
    x.add_argument("--end", required=True)
    x.add_argument("--symbol", action="append")
    x.add_argument("--out")
    x = sub.add_parser("shadow-parity", help="影子管道：舊路徑實際收下的 K 線 vs 主 K 線，比較帳本（唯讀；請給帳本副本）")
    paths(x)
    x.add_argument("--journal", required=True, action="append", help="影子管道目錄（含 ledger.sqlite3）的副本")
    x.add_argument("--switch-at", help="從這一刻起改用主 K 線（預設該管道 start）")
    x.add_argument("--out")
    p.set_defaults(func=command)


def _context(args):
    from ..bridge.collection import CATALOG_SPECS, merged_symbols
    from ..bridge.httpd import paths_from_settings
    from ..bridge.livestore import LiveStore
    from ..data import config
    from ..shadow.runner import BrokerEmpty
    from .builder import MasterBuilder, receiver_heartbeats
    from .policy import LiveCollectionPolicy, expand_policy_symbols, load_policy, master_dir
    from .store import MasterStore

    settings = config.settings()
    live_dir, state_file = paths_from_settings(settings, config.ROOT)
    live_dir = Path(args.live_dir) if getattr(args, "live_dir", None) else live_dir
    state_file = Path(args.state_file) if getattr(args, "state_file", None) else state_file
    root = Path(args.master_dir) if getattr(args, "master_dir", None) else master_dir(settings)
    explicit_policy = getattr(args, "policy", None)
    policy = load_policy(Path(explicit_policy) if explicit_policy else None)
    collection = None
    if not explicit_policy and not os.environ.get("FX_MASTER_POLICY"):
        collection = LiveCollectionPolicy(policy, settings=settings, state_file=state_file)
        policy = collection.current()
    requested = getattr(args, "symbol", None)
    if requested and not explicit_policy:
        extra_catalog = [s for s in requested if s in CATALOG_SPECS and s not in policy["symbols"]]
        if extra_catalog:
            policy = expand_policy_symbols(policy, [*policy["symbols"], *extra_catalog])
    live, symbols, store = LiveStore(live_dir), config.symbols(), MasterStore(root)
    if set(policy["symbols"]) - set(symbols):
        symbols = merged_symbols(symbols)
    broker_empty = BrokerEmpty(state_file)
    builder = MasterBuilder(live, store, symbols, policy, empty_ranges=broker_empty.ranges,
                            heartbeats=receiver_heartbeats(state_file))
    return {"settings": settings, "live": live, "symbols": symbols, "store": store, "policy": policy,
            "builder": builder, "broker_empty": broker_empty, "live_dir": live_dir, "state_file": state_file,
            "collection": collection}


def _dump(obj, out=None):
    text = json.dumps(obj, ensure_ascii=False, indent=2, default=str)
    if out:
        Path(out).write_text(text, encoding="utf-8")
    print(text)


def command(args):
    ctx = _context(args)
    policy, builder, store = ctx["policy"], ctx["builder"], ctx["store"]
    symbols = getattr(args, "symbol", None) or policy["symbols"]
    action = args.master_action
    if action == "build":
        while True:
            for symbol in symbols:
                started = time.perf_counter()
                status = builder.advance(symbol, now=args.now)
                waiting = status.get("waiting") or {}
                print(f"{symbol} 前沿 {status.get('frontier')} 本輪發布 {status.get('published_last_pass')} "
                      f"用時 {time.perf_counter() - started:.1f}s"
                      + (f" 等待 {waiting.get('minute')}：{waiting.get('reason')}" if waiting else ""), flush=True)
            if not args.loop:
                return
            time.sleep(args.poll_seconds)
            if not args.symbol and ctx["collection"] is not None:
                policy = ctx["collection"].current()
                builder = builder.with_policy(policy)
                symbols = policy["symbols"]
    if action == "status":
        _dump({symbol: builder.read_status(symbol) for symbol in policy["symbols"]})
        return
    if action == "verify":
        out = {}
        for symbol in symbols:
            out[symbol] = {"chain": store.verify_chain(symbol)}
            if args.replay:
                from .builder import MasterBuilder
                from .store import MasterStore
                front = store.frontier(symbol)
                if front is None:
                    continue
                with tempfile.TemporaryDirectory(prefix="fx-master-verify-") as tmp:
                    rebuilt = MasterStore(Path(tmp))
                    a = store.read(symbol, end=front[0] + pd.Timedelta(minutes=1), kinds=None)
                    MasterBuilder(ctx["live"], rebuilt, ctx["symbols"], policy,
                                  empty_ranges=ctx["broker_empty"].ranges).advance(
                        symbol, now=front[1] + pd.Timedelta(seconds=3), replay_start=a["time"].iloc[0])
                    b = rebuilt.read(symbol, kinds=None)
                    merged = a.merge(b, on="time", how="outer", suffixes=("", "_replay"), indicator=True)
                    diff = {}
                    for col in ("kind", "source", "master_basis", "master_decided_at"):
                        bad = merged[(merged["_merge"] == "both")
                                     & (merged[col].fillna("").astype(str)
                                        != merged[f"{col}_replay"].fillna("").astype(str))]
                        diff[col] = {"count": len(bad), "examples": bad["time"].head(5).astype(str).tolist()}
                    out[symbol]["replay"] = {"published": len(a), "replayed": len(b),
                                             "only_published": int((merged["_merge"] == "left_only").sum()),
                                             "only_replayed": int((merged["_merge"] == "right_only").sum()),
                                             "differences": diff}
        _dump(out)
        if not all(v["chain"]["ok"] for v in out.values()):
            sys.exit(1)
        return
    if action == "compare":
        from ..shadow.feed import load_routes
        from .compare import compare_feeds
        started = time.perf_counter()
        report = compare_feeds(ctx["live"], store, ctx["symbols"], load_routes(), ctx["broker_empty"],
                               args.start, args.end, symbols)
        report["elapsed_s"] = round(time.perf_counter() - started, 1)
        _dump(report, args.out)
        return
    if action == "shadow-parity":
        from .compare import shadow_parity
        results = []
        for journal in args.journal:
            from ..shadow.journal import Journal
            config_start = Journal(Path(journal)).info()[0]["start"]
            results.append(shadow_parity(Path(journal), store, args.switch_at or config_start))
        _dump(results, args.out)
        return
