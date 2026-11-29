"""fx live …：實盤並軌的命令列。

- fx live fxnext run|status：fx-next lane（只記不送，P2）
- fx live gateway run|status|probe|unfreeze：下單網關（P3；總開關預設關）
- fx live drill emit --step N：演練目標生產者（P3）
- fx live mt4order session|status：無介面下單 MT4 的 SSH 會話（服務 mt4-order-demo）
"""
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

    gw = sub.add_parser("gateway", help="下單網關（全帳戶唯一寫者；總開關 live_gateway.send_enabled 預設關）")
    ga = gw.add_subparsers(dest="gateway_action", required=True)
    ga.add_parser("run", help="長駐運行（launchd 服務 order-gateway 用這個）")
    gs = ga.add_parser("status", help="讀狀態檔")
    gs.add_argument("--json", action="store_true")
    gp = ga.add_parser("probe", help="對沖／先進先出探測（先停 order-gateway 服務；只在模擬帳戶、0.01 手）")
    gp.add_argument("--out", type=Path, help="結果檔（預設 config/broker_rules/<服務器>.json）")
    gu = ga.add_parser("unfreeze", help="解除某策略的凍結（寫控制檔，由運行中的網關讀取並記帳本）")
    gu.add_argument("strategy")

    dr = sub.add_parser("drill", help="演練目標生產者")
    da = dr.add_subparsers(dest="drill_action", required=True)
    de = da.add_parser("emit", help="寫出第 N 步的目標（0–8）")
    de.add_argument("--step", type=int, required=True)
    de.add_argument("--price", type=float, help="EURUSD 參考價（預設讀網關狀態檔裡 EA 回報的買價）")
    de.add_argument("--validity-min", type=float, default=120.0)

    mo = sub.add_parser("mt4order", help="無介面下單 MT4（Windows 工作站）")
    ma = mo.add_subparsers(dest="mt4order_action", required=True)
    ma.add_parser("session", help="保持遠端 terminal.exe 會話（launchd 服務 mt4-order-demo 用這個）")
    parser.set_defaults(func=command)


def command(args):
    if args.live_action == "gateway":
        return _gateway(args)
    if args.live_action == "drill":
        return _drill(args)
    if args.live_action == "mt4order":
        from .order_mt4 import main_session
        sys.exit(main_session())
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


def _gateway(args):
    from ..data import config
    from . import routing
    from .gateway_http import GatewayLocked, serve

    try:
        if args.gateway_action == "run":
            sys.exit(serve())
        if args.gateway_action == "probe":
            sys.exit(serve(probe=True, out=args.out))
        cfg = routing.load(config.settings())
        if args.gateway_action == "unfreeze":
            if args.strategy not in cfg.by_strategy():
                sys.exit(f"登記表裡沒有策略 {args.strategy}")
            d = cfg.directory / "control"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"unfreeze-{abs(hash(args.strategy))}.json").write_text(
                json.dumps({"action": "unfreeze", "strategy": args.strategy}), encoding="utf-8")
            print(f"已寫解凍請求；網關下一輪（約 1 秒）處理：{args.strategy}")
            return
        p = cfg.directory / "status.json"
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            sys.exit(f"沒有網關狀態檔 {p}（網關未運行過）")
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return
        print(f"網關：{st['mode']}（總開關 {'開' if st['send_enabled'] else '關'}）；更新 {st['updated_at']}")
        for r in st["gate_reasons"]:
            print(f"  不送原因：{r}")
        ea = st.get("ea")
        print("EA：" + ("無快照" if not ea else f"{ea['server']} #{ea['login']} {ea['trade_mode']}，快照 {ea['age_s']} 秒前，"
                                               f"{ea['orders']} 張票"))
        print(f"券商規則：{st['broker_rules']['mode']}（{st['broker_rules']['note']}）")
        for sid, s in st["strategies"].items():
            print(f"- {sid}（magic {s['magic']}{'，停用' if not s['enabled'] else ''}）：目標 seq {s['target_seq']}，"
                  f"{len(s['legs'])} 條 leg" + (f"，凍結：{s['frozen']}" if s["frozen"] else "")
                  + (f"，{s['hold']}" if s["hold"] else ""))
        for a in st["alerts"][:10]:
            print(f"  ! {a['at']} {a['strategy'] or ''} {a['msg']}")
    except (routing.RoutingError, GatewayLocked, OSError) as exc:
        sys.exit(f"下單網關：{exc}")


def _drill(args):
    import pandas as pd
    from ..data import config
    from . import drill, routing

    cfg = routing.load(config.settings())
    price = args.price
    if price is None:
        try:
            st = json.loads((cfg.directory / "status.json").read_text(encoding="utf-8"))
            price = st["ea"]["symbols"][cfg.broker_symbol("EURUSD")]["bid"]
        except (OSError, ValueError, KeyError, TypeError):
            sys.exit("讀不到 EA 回報的 EURUSD 買價；請用 --price 指定")
    books = drill.emit(cfg.targets_dir, args.step, ref_price=price, now=pd.Timestamp.now(tz="UTC"),
                       validity=pd.Timedelta(minutes=args.validity_min))
    for b in books:
        print(f"{b['pipeline']} seq {b['seq']}：部位 {[l['leg_id'] for l in b['positions']]}，"
              f"掛單 {[l['leg_id'] for l in b['pending']]}，有效至 {b['valid_until']}")
