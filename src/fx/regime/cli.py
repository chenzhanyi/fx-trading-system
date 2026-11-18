"""CLI adapter; main fx CLI may call register(subparsers) without importing service side effects."""
from __future__ import annotations

import argparse
import json


def cmd_label(args) -> None:
    from .service import label_symbol
    result = label_symbol(args.symbol, args.timeframe)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_report(args) -> None:
    from .service import report_strategy
    result = report_strategy(args.strategy)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def register(subparsers) -> argparse.ArgumentParser:
    """Register top-level `fx regime label|report` commands on fx's subparsers."""
    regime = subparsers.add_parser("regime", help="純價格市況標記與策略市況報表")
    actions = regime.add_subparsers(dest="regime_action", required=True)
    label = actions.add_parser("label", help="生成配置範圍內的 M1/M15 市況標籤")
    label.add_argument("--symbol", required=True, help="市況配置內的品種")
    label.add_argument("--timeframe", required=True, help="市況配置內的週期")
    label.set_defaults(func=cmd_label)
    report = actions.add_parser("report", help="生成策略 × 市況分組成績表")
    report.add_argument("--strategy", required=True)
    report.set_defaults(func=cmd_report)
    return regime
