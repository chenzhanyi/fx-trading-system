"""命令行入口：python -m fx <命令>。"""
from __future__ import annotations

import argparse
import sys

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
    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
