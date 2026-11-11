"""命令行入口：python -m fx <命令>。"""
from __future__ import annotations

import argparse
import re
import sys

import yaml

from .data import archive, config, derived, oanda, quality


def _symbols(args) -> dict:
    allsym = config.symbols()
    if not args.symbols:
        return allsym
    missing = [s for s in args.symbols if s not in allsym]
    if missing:
        sys.exit(f"config/symbols.yaml 沒有品種 {missing}")
    return {s: allsym[s] for s in args.symbols}


def cmd_import_archive(args):
    root = config.path("archive_root")
    years = set(args.years) if args.years else None
    for sym, spec in _symbols(args).items():
        archive.import_symbol(sym, spec, root, config.data_dir(), years=years)


def cmd_fetch_oanda(args):
    st = config.settings()["oanda"]
    client = oanda.Client(st["base_url"], config.oanda_key(),
                          timeout=st.get("timeout_s", 30), retries=st.get("retries", 4))
    for sym, spec in _symbols(args).items():
        r = oanda.fetch_symbol(client, sym, spec, config.data_dir(), st["start"],
                               page_size=st.get("page_size", 5000))
        print(f"{sym} 完成：{r}")


def cmd_build_derived(args):
    for sym in _symbols(args):
        derived.build(config.data_dir(), sym)


def cmd_quality_report(args):
    syms = _symbols(args)
    gap = args.gap_minutes or config.settings()["quality"]["gap_minutes"]
    rep = quality.build(config.data_dir(), syms, gap)
    rep["derived"] = quality.derived_summary(config.data_dir(), syms)
    md, js = quality.write(rep, config.reports_dir())
    print(f"已寫 {md} 與 {js}")


def _param(kv: str):
    k, sep, v = kv.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError(f"參數格式應為 名=值，收到 {kv!r}")
    try:
        v = yaml.safe_load(v)
    except yaml.YAMLError:
        pass
    return k, v


def cmd_backtest(args):
    from datetime import datetime, timezone

    import pandas as pd

    from .backtest import CostModel, HoldoutPass, Sizing, run_backtest
    from .backtest.ledger import write_run
    from .backtest.segments import _ts, overlaps_holdout, segment_range
    from .data import store
    from .strategies import REGISTRY

    st = config.settings()
    bt, segs = st["backtest"], st["segments"]
    if args.segment:
        start, end = segment_range(segs, args.segment)
        end = end if end is not None else args.end
    else:
        start, end = args.start, args.end
    if start is None or end is None:
        sys.exit("須給 --segment，或同時給 --start 與 --end")
    start, end = _ts(start), _ts(end)
    if not start < end:
        sys.exit("--start 須早於 --end")
    if args.strategy not in REGISTRY:
        sys.exit(f"未知策略 {args.strategy}，可選 {sorted(REGISTRY)}")
    if args.tag and not re.fullmatch(r"[A-Za-z0-9-]{1,32}", args.tag):
        sys.exit("--tag 只能是 1–32 個英文字母、數字或連字號")
    # 讀數據之前先擋一次（不寫記錄）；真正的守衛與使用記錄在 run_backtest 裡，同一條路。
    holdout = overlaps_holdout(segs, start, end)
    if holdout and not args.holdout:
        sys.exit(f"區間 {start} ~ {end} 與保留段重疊；確需使用請加 --holdout")

    strategy = REGISTRY[args.strategy](**dict(args.param or []))
    cost = CostModel(args.cost or bt["cost_model"],
                     args.spread if args.spread is not None else bt.get("spread_pips"),
                     args.slippage if args.slippage is not None else bt.get("slippage_pips", 0.0))
    if args.lots is not None:
        sizing = Sizing("fixed", lots=args.lots)
    elif args.risk is not None:
        sizing = Sizing("risk", risk_pct=args.risk)
    else:
        sizing = Sizing(bt["sizing"], lots=bt["lots"], risk_pct=bt["risk_pct"])
    spec = config.symbol(args.symbol)

    warm = start - pd.Timedelta(days=args.warmup_days if args.warmup_days is not None else bt["warmup_days"])
    last = end - pd.Timedelta(minutes=1)
    years = range(warm.year, last.year + 1)
    t0 = datetime.now(timezone.utc)
    m1 = store.read_m1(config.data_dir(), args.symbol, years=years)
    if m1.empty:
        sys.exit(f"{args.symbol} 在 {list(years)} 年沒有 M1 數據")
    m1 = m1[(m1["time"] >= warm) & (m1["time"] + pd.Timedelta(minutes=1) <= end)].reset_index(drop=True)
    t1 = datetime.now(timezone.utc)
    res = run_backtest(m1, strategy, symbol=args.symbol, spec=spec, timeframe=args.tf, start=start,
                       end=end, cost=cost, sizing=sizing,
                       initial_balance=args.balance or bt["initial_balance"], segments=segs,
                       holdout=HoldoutPass(args.strategy) if args.holdout else None)
    t2 = datetime.now(timezone.utc)
    run_id = f"{t0:%Y%m%d-%H%M%S}_{args.strategy}_{args.symbol}_{args.tf}"
    if args.tag:
        run_id += f"_{args.tag}"
    run_dir = config.path("runs_dir") / run_id
    summary = write_run(run_dir, res, {
        "run_id": run_id, "strategy_key": args.strategy, "tag": args.tag, "segment": args.segment, "holdout": holdout, "warmup_from": warm,
        "m1_rows": len(m1), "load_seconds": (t1 - t0).total_seconds(),
        "run_seconds": (t2 - t1).total_seconds()})
    print(f"已寫 {run_dir}（讀數據 {(t1 - t0).total_seconds():.1f}s，回測 {(t2 - t1).total_seconds():.1f}s）")
    keys = ["n_trades", "win_rate", "payoff_ratio", "expectancy_pips", "expectancy_usd", "net_pnl_usd",
            "max_drawdown_usd", "max_drawdown_pct", "n_rejects"]
    for k in keys:
        print(f"  {k}: {summary.get(k)}")


def cmd_serve(args):
    from .web.server import serve

    if args.port == 8770:
        sys.exit("8770 端口留給別的服務，請換一個")
    serve(args.port)


def main(argv=None):
    p = argparse.ArgumentParser(prog="fx")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in [("import-archive", cmd_import_archive), ("fetch-oanda", cmd_fetch_oanda),
                     ("build-derived", cmd_build_derived), ("quality-report", cmd_quality_report)]:
        sp = sub.add_parser(name)
        sp.add_argument("--symbols", nargs="*", help="預設為 symbols.yaml 全部品種")
        sp.set_defaults(func=fn)
        if name == "import-archive":
            sp.add_argument("--years", nargs="*", type=int)
        if name == "quality-report":
            sp.add_argument("--gap-minutes", type=int)
    bp = sub.add_parser("backtest", help="單管道回測，輸出到 runs/<run_id>/")
    bp.set_defaults(func=cmd_backtest)
    bp.add_argument("--strategy", default="ma_cross")
    bp.add_argument("--symbol", default="EURUSD")
    bp.add_argument("--tf", default="M15", help="判定週期")
    bp.add_argument("--segment", choices=["tune", "validate", "holdout"])
    bp.add_argument("--start", help="UTC，含")
    bp.add_argument("--end", help="UTC，不含")
    bp.add_argument("--holdout", action="store_true", help="允許使用保留段（會記入 holdout_usage.log）")
    bp.add_argument("--cost", choices=["data", "fixed"])
    bp.add_argument("--spread", type=float, help="fixed 成本模型的點差（點）")
    bp.add_argument("--slippage", type=float, help="滑點（點）")
    g = bp.add_mutually_exclusive_group()
    g.add_argument("--lots", type=float, help="固定手數")
    g.add_argument("--risk", type=float, help="每筆風險佔權益的百分比")
    bp.add_argument("--balance", type=float, help="初始資金（美元）")
    bp.add_argument("--warmup-days", type=int)
    bp.add_argument("--param", type=_param, action="append", help="策略參數 名=值，可重複")
    bp.add_argument("--tag", help="附加在 run_id 末尾的標記（字母、數字、連字號），避免同秒重名")
    vp = sub.add_parser("serve", help="啟動分析平台（只綁 127.0.0.1）")
    vp.set_defaults(func=cmd_serve)
    vp.add_argument("--port", type=int, default=8801)
    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
