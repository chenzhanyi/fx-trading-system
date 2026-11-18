"""Command-line entry points for the shadow runner and its read-only ledger."""
from __future__ import annotations

import fcntl
import json
import math
import signal
import sqlite3
import sys
import time
from pathlib import Path

from ..backtest import CostModel, Sizing
from ..bridge.httpd import paths_from_settings
from ..bridge.livestore import LiveStore
from ..data import config
from .assignments import read_assignments
from .hosts import load_hosts
from .runner import BrokerEmpty, Pipeline, journal_for, journal_root, journals, load_closures, reconcile, register


def add_args(parser):
    commands = parser.add_subparsers(dest="shadow_action", required=True)
    add = commands.add_parser("add", help="啟用一條已凍結策略的影子管道")
    add.add_argument("name", metavar="管道代號")
    add.add_argument("--strategy", required=True, help="已凍結策略代號")
    add.add_argument("--source", required=True, help="實時數據頁顯示的來源代號")
    add.add_argument("--simulated", action="store_true", help="把管道標記為模擬行情")
    add.add_argument("--balance", type=float, help="每管道初始模擬資金（美元）")
    add.add_argument("--slippage", type=float, help="滑點（點）")
    add.add_argument("--warmup-days", type=int, help="從同一行情來源取多少天暖機")
    sizing = add.add_mutually_exclusive_group()
    sizing.add_argument("--lots", type=float, help="固定手數")
    sizing.add_argument("--risk", type=float, help="每筆風險佔權益的百分比")
    run = commands.add_parser("run", help="處理新行情並更新影子賬本")
    run.add_argument("--once", action="store_true", help="處理一輪後退出")
    run.add_argument("--poll-seconds", type=float, default=5)
    status = commands.add_parser("status", help="查看管道狀態或指定管道的完整賬本")
    status.add_argument("name", nargs="?")
    compare = commands.add_parser("compare", help="重放已記錄行情，逐筆對照影子賬本")
    compare.add_argument("name")
    commands.add_parser("auto-enroll", help="立即掃描一次：把通過篩選的已凍結策略自動加入影子運行")
    deploy = commands.add_parser("deploy-worker", help="經 SSH 安裝 Windows 影子工作程式")
    deploy.add_argument("worker")
    deploy.add_argument("--runtime", required=True, type=Path, help="Python 3.14 Windows 嵌入版 ZIP")
    deploy.add_argument("--wheels", required=True, type=Path, help="Windows 對應 wheel 目錄")
    parser.set_defaults(func=command)


def _add(args, root, settings):
    from ..strategies.loader import CODE_RE, STRATEGIES_DIR

    bt = settings["backtest"]
    if not CODE_RE.fullmatch(args.strategy):
        raise ValueError("策略代號不合法")
    if args.lots is not None:
        sizing = Sizing("fixed", lots=args.lots)
    elif args.risk is not None:
        sizing = Sizing("risk", risk_pct=args.risk)
    else:
        sizing = Sizing(bt["sizing"], lots=bt["lots"], risk_pct=bt["risk_pct"])
    slippage = args.slippage if args.slippage is not None else bt.get("slippage_pips", 0)
    balance = args.balance if args.balance is not None else bt["initial_balance"]
    warmup = args.warmup_days if args.warmup_days is not None else bt["warmup_days"]
    journal = register(root, args.name, STRATEGIES_DIR / args.strategy, args.source, symbols=config.symbols(),
                       cost=CostModel(bt["cost_model"], bt.get("spread_pips"), slippage), sizing=sizing,
                       initial_balance=balance, warmup_days=warmup, simulated=args.simulated,
                       source_digits=(settings.get("shadow") or {}).get("source_digits", {}))
    saved, _ = journal.info()
    print(f"{args.name} 已啟用（{saved['strategy']} v{saved['version']}，起點 {saved['start']}）")


def _run(root, live, *, once, poll_seconds, closures, delay_s, hosts=None, broker_empty=None, routes=None):
    if not math.isfinite(poll_seconds) or poll_seconds <= 0:
        raise ValueError("輪詢間隔須為正數")
    root.mkdir(parents=True, exist_ok=True)
    workers = {}
    with (root / ".runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("此影子賬本目錄已有運行程序") from None
        if not once:
            print(f"影子運行已啟動，賬本位於 {root}", flush=True)
        previous = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        try:
            while True:
                failed = False
                assignments = read_assignments(root) if hosts else {}
                for journal in journals(root):
                    name = journal.directory.name
                    pipeline_config, _ = journal.info()
                    route = (routes or {}).get(pipeline_config.get("symbol"))
                    if route and route.get("mode") == "paused":
                        continue
                    host = (hosts or {}).get(assignments.get(name))
                    if route and route.get("enabled") and route.get("only_local"):
                        host = None
                    if host is not None and not host.enabled:
                        host = None
                    try:
                        if name in workers and workers[name].host != host:
                            workers.pop(name).close()
                        if name not in workers:
                            workers[name] = Pipeline(journal, live, closures=closures, delay_s=delay_s, host=host,
                                                     broker_empty=broker_empty)
                        workers[name].tick()
                    except Exception as exc:
                        worker = workers.pop(name, None)
                        if worker is not None:
                            worker.close()
                        failed = True
                        message = f"{type(exc).__name__}: {exc}"
                        try:
                            _, status = journal.info()
                            if status.get("error") != message:
                                journal.set_status({**status, "state": "error", "error": message})
                                print(f"{name}：{message}", file=sys.stderr, flush=True)
                        except (OSError, sqlite3.Error) as storage_error:
                            print(f"{name}：{message}（{storage_error}）", file=sys.stderr, flush=True)
                if once:
                    return 1 if failed else 0
                time.sleep(poll_seconds)
        finally:
            signal.signal(signal.SIGTERM, previous)
            for worker in workers.values():
                worker.close()


def _auto_enroll(root, settings):
    from ..bridge.status import load_view
    from ..strategies.loader import STRATEGIES_DIR
    from .enroll import scan
    from .workstations import Workstations

    hosts = load_hosts(settings)
    symbols = config.symbols()
    _, state_file = paths_from_settings(settings, config.ROOT)
    inventory = lambda: [dict(row, state="paused") if row["state"] == "ready"
                         and (row.get("client") or {}).get("accepting") is False else row
                         for row in Workstations().dispatch_inventory(hosts)]
    return scan(root, STRATEGIES_DIR, settings, symbols, inventory=inventory, hosts=hosts,
                bridge_view=lambda: load_view(state_file, symbols))


def command(args):
    settings = config.settings()
    root = journal_root(settings)
    try:
        if args.shadow_action == "add":
            _add(args, root, settings)
        elif args.shadow_action == "run":
            live, state_file = paths_from_settings(settings, config.ROOT)
            closures = load_closures((settings.get("shadow") or {}).get("closures", []))
            delay_s = float(settings.get("bridge", {}).get("live_max_delay_s", 180))
            if not math.isfinite(delay_s) or delay_s < 0:
                raise ValueError("bridge.live_max_delay_s 須為非負數")
            from .feed import ContinuousLiveStore, load_routes
            routes = load_routes()
            live_store = ContinuousLiveStore(LiveStore(live), config.symbols(), routes)
            rc = _run(root, live_store, once=args.once, poll_seconds=args.poll_seconds,
                      closures=closures, delay_s=delay_s, hosts=load_hosts(settings),
                      broker_empty=BrokerEmpty(state_file), routes=routes)
            if rc:
                sys.exit(rc)
        elif args.shadow_action == "auto-enroll":
            print(json.dumps(_auto_enroll(root, settings), ensure_ascii=False, indent=2))
        elif args.shadow_action == "compare":
            # Replay reads only the ledger; closures only feed the informational hole count.
            journal = journal_for(root, args.name)
            saved, _ = journal.info()
            closures = load_closures((settings.get("shadow") or {}).get("closures", []))
            result = reconcile(journal, closures.get((saved["source"], saved["symbol"]), ()))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result["passed"] is not True:
                sys.exit(1)
        elif args.shadow_action == "deploy-worker":
            from .deploy import deploy
            host = load_hosts(settings).get(args.worker)
            if host is None:
                raise ValueError("找不到工作站")
            print(json.dumps(deploy(host, args.runtime, args.wheels), ensure_ascii=False))
        else:
            if args.name:
                result = journal_for(root, args.name).read_snapshot(limit=-1)
            else:
                result = [{"config": cfg, "status": state} for cfg, state in (j.info() for j in journals(root))]
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except KeyboardInterrupt:
        return
    except (ValueError, OSError, sqlite3.Error) as exc:
        sys.exit(f"影子運行：{exc}")
