#!/usr/bin/env python3
"""從工作站已回傳的事件、目標持倉單和影子快照核對策略包交接。唯讀，可在 Mac 離線使用。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fx.diag.edge_evidence import host_directory
from fx.diag.package_field_check import check
from fx.shadow.edge_apply import edge_data_dir


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="工作站代號")
    parser.add_argument("--edge-dir", type=Path, help="Mac 回傳目錄")
    parser.add_argument("--pipeline", help="只查指定管道")
    parser.add_argument("--version", type=int, help="只查此版本的新增或退役")
    parser.add_argument("--rule", choices=("added", "removed"), help="只核對新增或退役")
    parser.add_argument("--after-seq", type=int, help="另列此回傳序號之後新生效的交接數，保留完整驗收判定")
    args = parser.parse_args(argv)
    try:
        directory = host_directory(args.edge_dir or edge_data_dir(), args.host)
        report = check(directory, pipeline=args.pipeline, version=args.version, rule=args.rule,
                       after_seq=args.after_seq)
    except (ValueError, OSError) as exc:
        report = {"result": "未驗", "reason": str(exc)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["result"] == "通過" else 1


if __name__ == "__main__":
    raise SystemExit(main())
