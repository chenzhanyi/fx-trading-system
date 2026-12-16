#!/usr/bin/env python3
"""核對 fx-next 紙上市價入場偏差，以本機既有報告與網關事件逐筆溯源。"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fx.live.paper_evidence import format_evidence, inspect_evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path, help="紙上對照 report.json，同目錄須有 trades.jsonl")
    parser.add_argument("--journal", required=True, type=Path, help="原紙上網關的 journal.sqlite")
    parser.add_argument("--item", action="append", default=[], help="完整差異編號，可重複。預設查全部未說明的紙上入場差異")
    parser.add_argument("--server", help="指定帳戶伺服器，與 --login 一起使用")
    parser.add_argument("--login", type=int, help="指定帳號")
    parser.add_argument("--json", action="store_true", help="輸出 JSON")
    args = parser.parse_args(argv)
    if (args.server is None) != (args.login is None) or (args.login is not None and args.login <= 0):
        parser.error("指定帳戶須同時提供伺服器與正整數帳號")
    account = (args.login, args.server) if args.server is not None else None
    try:
        result = inspect_evidence(args.report, args.journal, item_ids=args.item, account=account)
    except (KeyError, OSError, sqlite3.Error, TypeError, ValueError) as exc:
        message = {"status": "證據不足", "detail": str(exc)}
        print(json.dumps(message, ensure_ascii=False) if args.json else f"證據不足　{exc}")
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_evidence(result))
    return int(any(item["status"] == "證據不足" for item in result["items"]))


if __name__ == "__main__":
    raise SystemExit(main())
