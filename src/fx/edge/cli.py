"""fx edge run | status | hold | release | outbox follow --from N | outbox verify | pull --host ID"""
from __future__ import annotations

import json
import sys


def add_args(p):
    sub = p.add_subparsers(dest="edge_action", required=True)
    x = sub.add_parser("run", help="工作站執行器：本機收行情（預設 127.0.0.1:80）＋ 狀態埠，寄件匣只追加")
    x.add_argument("--mt4-port", type=int, help="覆蓋 edge.mt4_port")
    x.add_argument("--status-port", type=int, help="覆蓋 edge.status_port")
    x.set_defaults(func=cmd_run)
    x = sub.add_parser("status", help="打印執行器狀態檔（JSON）")
    x.set_defaults(func=cmd_status)
    x = sub.add_parser("hold", help="建立 run/hold：執行器退出（碼 4）且被擋住不能再啟動（冪等）")
    x.set_defaults(func=cmd_hold)
    x = sub.add_parser("release", help="刪除 run/hold（冪等）")
    x.set_defaults(func=cmd_release)
    ob = sub.add_parser("outbox", help="寄件匣：follow（給 Mac 經 SSH 拉）| verify")
    osub = ob.add_subparsers(dest="outbox_action", required=True)
    x = osub.add_parser("follow", help="stdout 串流記錄、stdin 收 ack（協議版本 1）")
    x.add_argument("--from", dest="from_seq", type=int, required=True, help="從哪個 seq 起（含，≥ 1）")
    x.set_defaults(func=cmd_follow)
    x = osub.add_parser("verify", help="從頭驗整條雜湊鏈")
    x.set_defaults(func=cmd_verify)
    x = sub.add_parser("pull", help="Mac 端：長駐拉取工作站寄件匣並轉送本機接收端")
    x.add_argument("--host", required=True, help="settings 的 shadow.workers 主機代號")
    x.set_defaults(func=cmd_pull)


def _fail(code: int):
    if code:
        sys.exit(code)


def cmd_run(args):
    from .runner import run
    from .settings import EdgeConfigError, load
    try:
        ecfg, st = load()
    except EdgeConfigError as e:
        sys.exit(f"執行器沒有啟動：{e}")
    if args.mt4_port is not None:
        ecfg.mt4_port = args.mt4_port
    if args.status_port is not None:
        ecfg.status_port = args.status_port
    _fail(run(ecfg, st))


def cmd_hold(args):
    from .settings import load
    ecfg, _ = load()
    ecfg.hold_file.parent.mkdir(parents=True, exist_ok=True)
    existed = ecfg.hold_file.exists()
    ecfg.hold_file.write_text("hold\n", encoding="utf-8")
    print(f"hold：{'已存在，維持' if existed else '已建立'} {ecfg.hold_file}")


def cmd_release(args):
    from .settings import load
    ecfg, _ = load()
    try:
        ecfg.hold_file.unlink()
        print(f"release：已刪除 {ecfg.hold_file}")
    except FileNotFoundError:
        print(f"release：本來就沒有 {ecfg.hold_file}")


def cmd_status(args):
    from .settings import load
    ecfg, _ = load()
    try:
        print(ecfg.status_file.read_text(encoding="utf-8"))
    except OSError:
        sys.exit(f"沒有狀態檔 {ecfg.status_file}（執行器沒在跑過？）")


def cmd_follow(args):
    from .follow import main
    _fail(main(args.from_seq))


def cmd_verify(args):
    from .outbox import Outbox
    from .settings import load
    ecfg, _ = load()
    res = Outbox(ecfg.outbox_dir, writer=False).verify()
    print(json.dumps(res, ensure_ascii=False, indent=1))
    _fail(0 if res["ok"] else 2)


def cmd_pull(args):
    from .pull import main
    _fail(main(args.host))
