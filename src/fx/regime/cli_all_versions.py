"""Version router; v1/v2 handlers remain the frozen existing CLI implementation."""
from __future__ import annotations

import argparse
import json


def _run(args):
    version = args.version
    if version in ("v1", "v2"):
        from . import cli_versions
        cli_versions._run(args)
        return
    from . import service_v3
    if args.regime_action == "label":
        if args.timeframe == "ALL":
            result = service_v3.label_all_timeframes(args.symbol, version=version)
        else:
            result = service_v3.label_symbol(args.symbol, args.timeframe, version=version)
    elif args.regime_action == "quality":
        result = service_v3.quality_report(args.symbol, version=version)
    else:
        result = service_v3.report_strategy(args.strategy, version=version)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def register(subparsers) -> argparse.ArgumentParser:
    regime = subparsers.add_parser("regime", help="純價格市況標記與策略市況報表")
    actions = regime.add_subparsers(dest="regime_action", required=True)
    label = actions.add_parser("label", help="生成市況標籤")
    label.add_argument("--symbol", required=True)
    label.add_argument("--timeframe", required=True, choices=("M1", "M15", "ALL"))
    label.add_argument("--version", choices=("v1", "v2", "v3", "v-final"), default="v1")
    label.set_defaults(func=_run)
    quality = actions.add_parser("quality", help="執行純價格標籤品質評估")
    quality.add_argument("--symbol", required=True)
    quality.add_argument("--version", choices=("v2", "v3", "v-final"), default="v2")
    quality.set_defaults(func=_run)
    report = actions.add_parser("report", help="生成策略 × 市況分組報表")
    report.add_argument("--strategy", required=True)
    report.add_argument("--version", choices=("v1", "v2", "v3", "v-final"), default="v1")
    report.set_defaults(func=_run)
    return regime
