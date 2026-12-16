"""fx live …：實盤並軌的命令列。

- fx live fxnext run|status：fx-next lane（只記不送，P2）
- fx live gateway run|status|probe|unfreeze：下單網關（P3；總開關預設關）
- fx live gateway resume|replay-decisions：P4 組合風控的人工恢復與決定重算
- fx live gateway halt|close-all：全停新風險、全部平倉（兩步確認，設計草案第十節）
- fx live compare run|status|import|explain：紙上對照期逐筆對照（P5）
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
    gr = ga.add_parser("resume", help="人工恢復：解除全帳戶全停（峰值回撤）或某策略的連虧／最大回撤熔斷（寫控制檔，網關記帳本）")
    gr.add_argument("--reason", required=True, help="恢復原因（記進帳本）")
    gr.add_argument("--strategy", help="只解除這條策略的連虧與最大回撤熔斷（峰值重設為當下權益）；不給 ⟹ 解除全帳戶全停")
    gh = ga.add_parser("halt", help="全停新風險：所有策略（真倉與紙上）停止新增風險，減倉照常；記帳本，重啟仍在，"
                                    "resume（不帶 --strategy）解除")
    gh.add_argument("--reason", required=True, help="全停原因（記進帳本）")
    gc = ga.add_parser("close-all", help="全部平倉（兩步）：先 --reason 取得確認碼（60 秒內有效），再 --confirm 確認碼；"
                                         "只平帶已登記策略 magic 的票據，人手單／孤兒單不動；同時全停新風險")
    gcx = gc.add_mutually_exclusive_group(required=True)
    gcx.add_argument("--reason", help="第一步：發起請求（記進帳本），印出確認碼與期限")
    gcx.add_argument("--confirm", metavar="CODE", help="第二步：用確認碼確認（過期或不對 ⟹ 不執行）")
    gc.add_argument("--json", action="store_true")
    gd = ga.add_parser("replay-decisions", help="用帳本裡記下的輸入重算每一次風控決定，比對是否一致（唯讀）")
    gd.add_argument("--journal", type=Path, help="帳本路徑（預設網關目錄下的 journal.sqlite）")
    gd.add_argument("--json", action="store_true")

    cp = sub.add_parser("compare", help="紙上對照期：lane 交易與同事記錄（或離線回測）逐筆對照")
    ca = cp.add_subparsers(dest="compare_action", required=True)
    cr = ca.add_parser("run", help="重跑對照（只寫 data/live_compare/<管道>/）")
    cr.add_argument("--pipeline", help="只跑這條管道（預設：登記了 compare 的全部管道）")
    cr.add_argument("--registry", type=Path)
    cs = ca.add_parser("status", help="讀對照結果（不重跑）")
    cs.add_argument("--pipeline")
    cs.add_argument("--registry", type=Path)
    cs.add_argument("--json", action="store_true")
    ci = ca.add_parser("import", help="把同事提供的記錄（shadow_trades.jsonl 或 trades.csv）放進對照基準目錄")
    ci.add_argument("--pipeline", required=True)
    ci.add_argument("file", type=Path)
    ce = ca.add_parser("explain", help="給一條不一致填說明（寫進 explanations.json，重跑保留）")
    ce.add_argument("--pipeline", required=True)
    ce.add_argument("id", help="不一致的編號（report.json 的 mismatches[].id）")
    ce.add_argument("text", help="說明；空字串＝清除")

    dr = sub.add_parser("drill", help="演練目標生產者")
    da = dr.add_subparsers(dest="drill_action", required=True)
    de = da.add_parser("emit", help="寫出第 N 步的目標（0–11；9 掛單成交重錨、10 分批止盈、11 全平）")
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
    if args.live_action == "compare":
        return _compare(args)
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
        st = config.settings()
        cfg = routing.load(st)
        if args.gateway_action not in ("status", "replay-decisions"):
            routing.require_mac_owner(st, cfg.account.server)
        if args.gateway_action == "unfreeze":
            if args.strategy not in cfg.by_strategy():
                sys.exit(f"登記表裡沒有策略 {args.strategy}")
            write_control(cfg.directory, {"action": "unfreeze", "strategy": args.strategy})
            print(f"已寫解凍請求；網關下一輪（約 1 秒）處理：{args.strategy}")
            return
        if args.gateway_action == "resume":
            if args.strategy is not None and args.strategy not in cfg.by_strategy():
                sys.exit(f"登記表裡沒有策略 {args.strategy}")
            if not args.reason.strip():
                sys.exit("--reason 不能是空白")
            write_control(cfg.directory, {"action": "resume", "reason": args.reason.strip(),
                                          "strategy": args.strategy})
            print("已寫恢復請求；網關下一輪處理（回撤全停要等收到 EA 淨值），結果見 fx live gateway status 的告警與帳本："
                  + (args.strategy or "全帳戶（人工全停與回撤全停）"))
            return
        if args.gateway_action == "halt":
            if not args.reason.strip():
                sys.exit("--reason 不能是空白")
            write_control(cfg.directory, {"action": "halt", "reason": args.reason.strip(), "by": "cli"})
            print("已寫全停請求；網關下一輪（約 1 秒）處理：所有策略停止新增風險，減倉照常。"
                  "解除：fx live gateway resume --reason …" + gateway_liveness(cfg.directory))
            return
        if args.gateway_action == "close-all":
            if args.reason is not None:
                if not args.reason.strip():
                    sys.exit("--reason 不能是空白")
                out = request_close_all(cfg.directory, args.reason.strip())
                if args.json:
                    print(json.dumps(out, ensure_ascii=False))
                    return
                print(f"全部平倉請求已寫入。確認碼：{out['code']}（{out['expires_local']} 前有效，約 "
                      f"{int(CLOSE_ALL_TTL_S)} 秒）\n只平帶已登記策略 magic 的系統票據；人手單（magic 0）、孤兒單不動；"
                      f"同時全停新風險，之後要 resume 才恢復。\n確認：fx live gateway close-all --confirm {out['code']}"
                      + gateway_liveness(cfg.directory))
                return
            out = confirm_close_all(cfg.directory, args.confirm.strip())
            if args.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                print(out["message"])
            sys.exit(0 if out["ok"] else 1)
        if args.gateway_action == "replay-decisions":
            from .gateway import JOURNAL_FILE
            from .risk_gate import replay_decisions
            path = args.journal or (cfg.directory / JOURNAL_FILE)
            if not Path(path).is_file():
                sys.exit(f"沒有帳本 {path}")
            res = replay_decisions(path)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=1))
            else:
                print(f"風控決定 {res['decisions']} 筆（其中紙上 {res.get('paper_decisions', 0)} 筆；擋下 {res['refused']} 筆）；"
                      f"重算不一致 {len(res['mismatches'])} 筆")
                for m in res["mismatches"][:20]:
                    print(f"  ! 事件 {m['id']} {m['strategy']}：記錄 {m['recorded']['reasons']} ／重算 {m['recomputed']['reasons']}")
            sys.exit(0 if res["ok"] else 1)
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
        if st.get("halt"):
            print(f"人工全停新風險：{st['halt'].get('reason')}（{st['halt'].get('by')}；減倉照常，resume 解除）")
        rd = st.get("ready") or {}
        if rd and not rd.get("ready"):
            print(f"新增風險就緒：否（{rd.get('note')}）")
        ca = st.get("close_all") or {}
        if ca.get("in_progress") or ca.get("last"):
            last = ca.get("last") or {}
            print(f"全部平倉：最近 #{last.get('id')}（{last.get('reason')}{'，只記不送' if last.get('dry') else ''}），"
                  f"進行中 {ca.get('in_progress') or '無'}，已完成 {last.get('done') or '無'}")
        for x in st.get("stopless") or []:
            print(f"  ! 系統票據 #{x['ticket']} 券商端沒有止損已 {x['age_s']} 秒")
        rk = st.get("risk") or {}
        if rk:
            h = rk.get("holding") or {}
            sy = rk.get("system") or {}
            print(f"組合風控：帳戶淨值 {rk.get('equity')}（UTC {rk.get('day')}）"
                  + ("，全停中" if rk.get("halted") else "") + ("，今日虧損鎖" if rk.get("daily_locked") else ""))
            if sy:
                print(f"  系統單盈虧 {sy.get('pnl')}（已實現 {sy.get('realized')}／浮動 {sy.get('floating')}）；"
                      f"今日 {sy.get('day_change')}（{sy.get('day_change_pct')}%）；"
                      f"自峰值回撤 {sy.get('drawdown')}（{sy.get('drawdown_pct')}%）")
            if h:
                print(f"  系統單 {h.get('count')} 張；總止損風險 {h.get('open_risk_pct')}%；同事策略 {h.get('colleague_risk_pct')}%；"
                      f"美元多 {h.get('usd_long_x')}×／空 {h.get('usd_short_x')}×")
            um = rk.get("unmanaged") or {}
            if um.get("count"):
                print(f"  人手單／孤兒單 {um['count']} 張（不計入額度，只供參考）：止損風險 {um.get('open_risk_pct')}%，"
                      f"美元多 {um.get('usd_long_x')}×／空 {um.get('usd_short_x')}×，浮動 {um.get('floating')}")
        for sid, s in st["strategies"].items():
            print(f"- {sid}（magic {s['magic']}{'，紙上' if s.get('mode') == 'paper' else ''}"
                  f"{'，停用' if not s['enabled'] else ''}）：目標 seq {s['target_seq']}，"
                  f"{len(s['legs'])} 條 leg" + (f"，凍結：{s['frozen']}" if s["frozen"] else "")
                  + (f"，{s['hold']}" if s["hold"] else "")
                  + (f"，熔斷：{'、'.join(sorted(s['breaker']))}" if s.get("breaker") else "")
                  + (f"，最近被擋：{s['last_refusal']['leg_id']} {'、'.join(s['last_refusal']['reasons'])}"
                     if s.get("last_refusal") else ""))
            sts = s.get("stats") or {}
            if sts:
                print(f"    已實現 {sts.get('realized')}／浮動 {sts.get('floating')}／權益 {sts.get('equity')}；"
                      f"峰值 {sts.get('peak')}，回撤 {sts.get('drawdown')}（{sts.get('drawdown_pct')}%，上限 "
                      f"{sts.get('max_drawdown_pct')}%）；已平倉 {sts.get('closed_segments')} 段")
        pp = st.get("paper") or {}
        if pp.get("strategies"):
            print(f"紙上帳（只記不送，不佔真帳戶額度）：最近成交 {len(pp.get('fills') or [])} 筆，已平倉段 {pp.get('closed_segments')}")
            for f in (pp.get("fills") or [])[:5]:
                print(f"  {f['strategy']} {f['op']} {f['leg_id']} {f['side']} {f['lots']} 手 @ {f['price']}")
        for a in st["alerts"][:10]:
            print(f"  ! {a['at']} {a['strategy'] or ''} {a['msg']}")
    except (routing.RoutingError, GatewayLocked, OSError) as exc:
        sys.exit(f"下單網關：{exc}")


def _compare(args):
    import shutil
    from ..data import config
    from . import paper_compare as pc
    from .fx_next_registry import RegistryError, load_registry

    settings = config.settings()
    try:
        specs = [s for s in load_registry(args.registry if hasattr(args, "registry") else None, settings)]
    except RegistryError as exc:
        sys.exit(f"紙上對照：{exc}")
    by_id = {s.id: s for s in specs}
    if args.pipeline and args.pipeline not in by_id:
        sys.exit(f"登記表沒有管道 {args.pipeline}")
    if args.compare_action == "import":
        src = args.file
        if src.name not in ("shadow_trades.jsonl", "trades.csv"):
            sys.exit("只收 shadow_trades.jsonl（上游影子帳本）或 trades.csv（上游逐筆）")
        spec = by_id[args.pipeline]
        dest = pc.compare_dir(spec.id, settings) / "reference"
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest / src.name)
        got = pc.read_reference_dir(dest, symbol=spec.symbol, version=None)
        print(f"已放入 {dest / src.name}：{spec.symbol} 共 {len(got['trades'] or [])} 筆可對照")
        return
    if args.compare_action == "explain":
        p = pc.compare_dir(args.pipeline, settings) / "explanations.json"
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            sys.exit(f"沒有說明檔 {p}（先跑 fx live compare run）")
        if args.id not in (doc.get("items") or {}):
            sys.exit(f"沒有這條不一致：{args.id}")
        doc["items"][args.id]["explanation"] = args.text.strip()
        pc._atomic_text(p, json.dumps(doc, ensure_ascii=False, indent=1) + "\n")
        print(f"已記下說明；下一次對照生效：{args.id}")
        return
    chosen = [by_id[args.pipeline]] if args.pipeline else [s for s in specs if s.compare]
    if not chosen:
        sys.exit("登記表裡沒有登記 compare 的管道")
    fail = False
    for spec in chosen:
        if args.compare_action == "run":
            try:
                rep = pc.run_pipeline(spec, settings)
            except Exception as exc:                     # noqa: BLE001 — 逐條報告，不中斷其他管道
                print(f"- {spec.id}：對照失敗：{type(exc).__name__}: {exc}")
                fail = True
                continue
        else:
            rep = pc.read_report(spec.id, settings)
            if getattr(args, "json", False):
                print(json.dumps(rep, ensure_ascii=False, indent=1))
                continue
        _print_compare(spec.id, rep, pc.compare_dir(spec.id, settings))
    if fail:
        sys.exit(1)


def _print_compare(pid, rep, where):
    from . import paper_compare as pc
    if not rep or not rep.get("summary"):
        print(pc.summary_text(pid, rep))
        return
    s, ref = rep["summary"], rep.get("reference") or {}
    print(f"- {pid}（{rep['strategy_id']}）：基準 {ref.get('kind')}；起點 {s['start_date']}，第 {s['days_elapsed']} 天；"
          f"已對照到 {rep.get('through_utc')}")
    print(f"  已比 {s['trades_compared']} 筆，一致 {s['matched']}，不一致 {s['mismatched_trades']} 筆"
          f"（{s['mismatches']} 條，未說明 {s['unexplained']}；分類 "
          + "、".join(f"{k} {v}" for k, v in s["by_category"].items() if v) + "）"
          + f"；持倉中未比 {s['open_not_compared']}；無效目標 {s['invalid_books']} 份")
    pp = s.get("paper") or {}
    print(f"  紙上成交 {pp.get('fills')} 筆，平均滑點 {pp.get('avg_slippage_pips')} 點，最大 {pp.get('max_abs_slippage_pips')} 點")
    print("  通過：" + ("是" if s["pass"] else "否（" + "；".join(s["pass_reasons"]) + "）"))
    for m in rep.get("mismatches", [])[:20]:
        if not m.get("explained"):
            print(f"  ! [{m['category']}] {m['id']}：{m['detail']}")
    if rep.get("last_error"):
        print(f"  最近一次自動重跑失敗：{rep['last_error'].get('error')}")
    print(f"  結果：{where}/report.json、trades.jsonl；說明填在 explanations.json")


CLOSE_ALL_TTL_S = 60.0


def gateway_liveness(directory: Path, max_age_s: float = 15.0) -> str:
    """網關沒在跑（狀態檔超過 max_age_s 沒更新）⟹ 返回一句提醒；在跑 ⟹ 空字串。"""
    import time
    try:
        p = Path(directory) / "status.json"
        if time.time() - p.stat().st_mtime <= max_age_s:
            return ""
    except OSError:
        pass
    return "\n注意：網關看起來沒在運行（狀態檔不新）；請求會留到網關啟動時處理（全部平倉確認碼 60 秒後過期）。"


def request_close_all(directory: Path, reason: str, *, by: str = "cli", now: float | None = None) -> dict:
    """全部平倉第一步：產生確認碼與期限，寫控制檔（網關讀到後記帳本 close_all_request）。"""
    import secrets
    import time
    from datetime import datetime, timezone
    code = f"{secrets.randbelow(10 ** 6):06d}"
    exp = (time.time() if now is None else now) + CLOSE_ALL_TTL_S
    write_control(directory, {"action": "close_all_request", "code": code, "expires_at": exp, "reason": reason, "by": by})
    return {"ok": True, "code": code, "expires_at": exp,
            "expires_utc": datetime.fromtimestamp(exp, timezone.utc).isoformat(timespec="seconds"),
            "expires_local": datetime.fromtimestamp(exp).strftime("%H:%M:%S")}


def confirm_close_all(directory: Path, code: str, *, by: str = "cli", wait_s: float = 20.0) -> dict:
    """全部平倉第二步：寫確認控制檔，等網關處理（看狀態檔裡帶同一確認碼的告警），返回結果。
    等不到 ⟹ ok=False；控制檔還在，網關之後讀到時只要確認碼未過期仍會執行（訊息照實說）。"""
    import time
    from datetime import datetime
    start = time.time()
    write_control(directory, {"action": "close_all_confirm", "code": code, "by": by})
    deadline = start + wait_s
    while time.time() < deadline:
        time.sleep(0.3)
        try:
            st = json.loads((Path(directory) / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for a in st.get("alerts") or []:
            try:
                at = datetime.fromisoformat(a["at"]).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
            msg = a.get("msg") or ""
            if at >= start - 1 and msg.startswith("全部平倉") and f"（確認碼 {code[:16]}）" in msg:
                ok = msg.startswith("全部平倉：")
                return {"ok": ok, "message": msg, "close_all": st.get("close_all"), "halt": st.get("halt")}
    return {"ok": False, "pending": True,
            "message": "已寫確認，但網關在 {:.0f} 秒內未回報結果；確認檔仍在，網關讀到時仍可能在確認碼期限內執行"
                       "（請看 fx live gateway status）".format(wait_s) + gateway_liveness(directory)}


def write_control(directory: Path, payload: dict) -> Path:
    """寫一個控制檔給運行中的網關（每輪讀取、處理後刪除）。檔名唯一，原子寫入。"""
    import os
    import secrets
    d = Path(directory) / "control"
    d.mkdir(parents=True, exist_ok=True)
    name = f"{payload['action']}-{secrets.token_hex(6)}.json"
    tmp = d / f".{name}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, d / name)
    return d / name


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
