#!/usr/bin/env python3
"""在 Mac 演練暫停回傳 24 小時。--finish 立即解除暫停，之後可重跑取得同一次核對。"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fx.diag import outage_drill as drill
from fx.diag.edge_evidence import host_directory
from fx.edge.filelock import LockHeld
from fx.shadow.edge_apply import edge_data_dir
from fx.shadow.runner import journal_root


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    for flag, help_text in (("plan", "只讀預檢"), ("start", "要求 Mac 暫停這台的回傳"),
                            ("status", "查看這次演練"), ("finish", "恢復 Mac 回傳並核對")):
        action.add_argument("--" + flag, action="store_const", dest="action", const=flag, help=help_text)
    parser.add_argument("--host", required=True, help="工作站代號")
    parser.add_argument("--edge-dir", type=Path, help="Mac 回傳目錄（內含各工作站子目錄）")
    parser.add_argument("--shadow-dir", type=Path, help="Mac 影子帳本根目錄")
    parser.add_argument("--wait-seconds", type=float, default=60, help="結束核對最多等待秒數，預設 60")
    args = parser.parse_args(argv)
    if not math.isfinite(args.wait_seconds) or args.wait_seconds < 0:
        parser.error("等待秒數必須是非負的有限數字")
    try:
        directory = host_directory(args.edge_dir or edge_data_dir(), args.host)
        root = args.shadow_dir or journal_root()
        if args.action == "finish":
            deadline = time.monotonic() + args.wait_seconds
            while True:
                result = drill.finish(directory, root, time.time())
                left = deadline - time.monotonic()
                if result.get("result") != "等待" or left <= 0:
                    break
                time.sleep(min(1, left))
        elif args.action == "status":
            result = drill.status(directory, time.time())
        else:
            func = drill.preflight if args.action == "plan" else drill.start
            result = func(directory, root, time.time())
        rc = 0 if args.action == "status" or (result.get("ok", True) and
                                               result.get("result", "通過") == "通過") else 1
    except (OSError, ValueError, LockHeld) as exc:
        result, rc = {"result": "未驗", "reason": str(exc)}, 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
