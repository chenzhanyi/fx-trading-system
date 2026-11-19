"""Version router for the regime CLI; v1 handlers remain the original commands."""
from __future__ import annotations

import argparse
import json


def _run(args):
    if args.version == "v1":
        from . import cli as v1
        if args.regime_action == "label":
            v1.cmd_label(args)
        elif args.regime_action == "report":
            v1.cmd_report(args)
        else:
            raise ValueError("quality is available only for --version v2")
        return
    from . import service_v2
    if args.regime_action == "label":
        result = service_v2.label_symbol(args.symbol, args.timeframe)
    elif args.regime_action == "quality":
        result = service_v2.quality_report(args.symbol)
    else:
        result = service_v2.report_strategy(args.strategy)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def register(subparsers) -> argparse.ArgumentParser:
    regime = subparsers.add_parser("regime", help="純價格市況標記與策略市況報表")
    actions = regime.add_subparsers(dest="regime_action", required=True)
    label = actions.add_parser("label", help="生成市況標籤")
    label.add_argument("--symbol", required=True)
    label.add_argument("--timeframe", required=True)
    label.add_argument("--version", choices=("v1", "v2"), default="v1")
    label.set_defaults(func=_run)
    quality = actions.add_parser("quality", help="執行純價格 v2 標籤品質驗收")
    quality.add_argument("--symbol", required=True)
    quality.add_argument("--version", choices=("v1", "v2"), default="v2")
    quality.set_defaults(func=_run)
    report = actions.add_parser("report", help="生成策略 × 市況分組成績表")
    report.add_argument("--strategy", required=True)
    report.add_argument("--version", choices=("v1", "v2"), default="v1")
    report.set_defaults(func=_run)
    return regime
