"""fx live …：實盤並軌（只記不送）的命令列。目前只有 fx-next lane：fx live fxnext run|status。"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def add_args(parser):
    sub = parser.add_subparsers(dest="live_action", required=True)
    fxnext = sub.add_parser("fxnext", help="fx-next 原引擎 lane：每根判定 K 線記一份目標持倉單（不送單）")
    actions = fxnext.add_subparsers(dest="fxnext_action", required=True)
    run = actions.add_parser("run", help="長駐運行（launchd 服務 fxnext-live 用這個）")
    run.add_argument("--once", action="store_true", help="處理到沒有新進展就結束")
    run.add_argument("--poll-seconds", type=float, help="輪詢間隔（預設 settings.fx_next_live.poll_seconds）")
    run.add_argument("--registry", type=Path, help="登記表路徑（預設 config/fx_next_live.yaml）")
    run.add_argument("--now", help="固定時鐘（UTC ISO；只供補跑與測試）")
    status = actions.add_parser("status", help="各管道狀態（讀狀態檔，不觸發計算）")
    status.add_argument("--registry", type=Path)
    status.add_argument("--json", action="store_true")
    parser.set_defaults(func=command)


def command(args):
    from .fx_next_lane import LaneLocked, read_status, run
    from .fx_next_registry import RegistryError

    try:
        if args.fxnext_action == "run":
            result = run(once=args.once, poll_seconds=args.poll_seconds, registry=args.registry, now=args.now)
            if args.once:
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        else:
            data = read_status(registry=args.registry)
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
                return
            lane = data.get("lane") or {}
            print(f"lane：{data['root']}（目標持倉單在 {data['targets_root']}）；"
                  f"心跳 {lane.get('heartbeat', '無')}，PID {lane.get('pid', '無')}")
            for row in data["pipelines"]:
                st = row.get("status") or {}
                last = st.get("last_book") or {}
                flag = "［測試］" if row["test"] else ""
                print(f"- {row['id']}{flag}：{st.get('state', '未運行')}"
                      + (f"（{st.get('reason')}）" if st.get("reason") else "")
                      + f"；目標 {last.get('seq', 0)} 份，最近判定根 {last.get('as_of_bar', '無')}"
                      + (f"／{last.get('status')}" if last else "")
                      + f"；部位 {st.get('last_positions')}；已平倉 {st.get('trades')} 筆"
                      + f"；單次重跑 最近 {st.get('last_cycle_s')} 秒、最長 {st.get('max_cycle_s')} 秒")
    except (RegistryError, LaneLocked, ValueError, OSError) as exc:
        sys.exit(f"fx-next lane：{exc}")
