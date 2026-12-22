"""命令行入口：python -m fx <命令>。"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import re
import sqlite3
import sys
from pathlib import Path

import yaml

from .data import config, derived, quality


def _symbols(args) -> dict:
    allsym = config.symbols()
    command = getattr(args, "cmd", None)
    if command == "quality-report" or (command == "build-derived" and args.symbols):
        from .data.history_catalog import catalog
        allsym = catalog(config.data_dir(), allsym)
    if not args.symbols:
        return allsym
    missing = [s for s in args.symbols if s not in allsym]
    if missing:
        sys.exit(f"config/symbols.yaml 沒有品種 {missing}")
    return {s: allsym[s] for s in args.symbols}


def cmd_import_archive(args):
    from .data.history_catalog import import_missing

    try:
        count = import_missing(config.path("archive_root"), config.data_dir(), symbols=args.symbols, years=args.years)
    except (FileNotFoundError, ValueError) as exc:
        sys.exit(str(exc))
    print(f"共新增 {count} 份年度檔，已存在的檔案不變")


def cmd_fetch_oanda(args):
    from .data import oanda
    st = config.settings()["oanda"]
    client = oanda.Client(st["base_url"], config.oanda_key(),
                          timeout=st.get("timeout_s", 30), retries=st.get("retries", 4))
    for sym, spec in _symbols(args).items():
        r = oanda.fetch_symbol(client, sym, spec, config.data_dir(), st["start"],
                               page_size=st.get("page_size", 5000))
        print(f"{sym} 完成：{r}")


def cmd_build_derived(args):
    for sym in _symbols(args):
        derived.build(config.data_dir(), sym)


def cmd_quality_report(args):
    syms = _symbols(args)
    gap = args.gap_minutes if args.gap_minutes is not None else config.settings()["quality"]["gap_minutes"]
    rep = quality.build(config.data_dir(), syms, gap)
    rep["derived"] = quality.derived_summary(config.data_dir(), syms)
    md, js = quality.write(rep, config.reports_dir())
    print(f"已寫 {md} 與 {js}")


def cmd_spread_report(args):
    """產生 M1 歷史與指定實時來源的點差一致性報告。"""
    from .data import spread_report

    try:
        report = spread_report.build(config.data_dir(), args.symbol, years=args.years,
                                     live_source=args.live_source)
    except KeyError as exc:
        sys.exit(f"無效品種或設定：{exc}")
    except ValueError as exc:
        sys.exit(f"參數或來源無效：{exc}")
    out_dir = Path(args.out)
    json_path, md_path = spread_report.write(report, out_dir)
    for hint in report.get("hints", []):
        print(f"提示：{hint}")
    archive_n = sum(int(row.get("spread_n", 0) or 0) for row in report.get("archive", []))
    live_rows = report.get("live", [])
    live_n = sum(int(row.get("spread_n", 0) or 0) for row in live_rows)
    flagged = sum(row.get("different") is True for row in report.get("comparison", []))
    print(f"摘要：歷史有效 M1 {archive_n} 根；實時有效 M1 {live_n} 根；超過 2 倍差異 {flagged} 組。")
    for row in live_rows:
        source = row.get("source", "(未分來源)")
        year = row.get("year", "全部年份")
        median = row.get("spread_median")
        median_text = "無" if median is None else f"{median:.3f} pip"
        print(f"  {source} {year}：{int(row.get('spread_n', 0) or 0)} 根，收盤點差中位數 {median_text}")
    print(f"已寫 {json_path} 與 {md_path}")


def _param(kv: str):
    k, sep, v = kv.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError(f"參數格式應為 名=值，收到 {kv!r}")
    try:
        v = yaml.safe_load(v)
    except yaml.YAMLError:
        pass
    return k, v


def cmd_backtest(args):
    from datetime import datetime, timezone

    import pandas as pd

    from .backtest import CostModel, HoldoutPass, Sizing, run_backtest
    from .backtest.ledger import (M1Fingerprint, fingerprint_m1_parquet, m1_file_identity,
                                  write_run)
    from .backtest.segments import (_ts, _v2_strategy_metadata, overlaps_holdout,
                                   requires_v2_holdout_receipt, segment_range)
    from .backtest.simulation import BALANCE_POLICY
    from .data import store
    from .data.resample import NY, DAY_START_HOUR
    from .strategies import BUILTIN, LOAD_ERRORS, REGISTRY

    rerun_audit = None
    if os.environ.get("FX_WEB_BACKTEST") == "1" and os.environ.get("FX_RERUN_AUDIT"):
        try:
            rerun_audit = json.loads(os.environ["FX_RERUN_AUDIT"])
        except (TypeError, ValueError):
            sys.exit("重跑稽核資料格式不正確，拒絕執行")
        if not isinstance(rerun_audit, dict):
            sys.exit("重跑稽核資料格式不正確，拒絕執行")

    st = config.settings()
    bt, segs = st["backtest"], st["segments"]
    if args.segment:
        start, end = segment_range(segs, args.segment)
        end = end if end is not None else args.end
    else:
        start, end = args.start, args.end
    if start is None or end is None:
        sys.exit("須給 --segment，或同時給 --start 與 --end")
    start, end = _ts(start), _ts(end)
    if not start < end:
        sys.exit("--start 須早於 --end")
    if args.strategy not in REGISTRY:
        if args.strategy in LOAD_ERRORS:
            sys.exit(f"策略 {args.strategy} 加載失敗：{LOAD_ERRORS[args.strategy]}")
        sys.exit(f"未知策略 {args.strategy}，可選 {sorted(REGISTRY)}")
    if args.tag and not re.fullmatch(r"[A-Za-z0-9-]{1,32}", args.tag):
        sys.exit("--tag 只能是 1–32 個英文字母、數字或連字號")
    if args.strategy not in BUILTIN:
        from .strategies import loader
        from .stratgen.trial_symbol import cross_symbol_block
        blocked = cross_symbol_block(loader.STRATEGIES_DIR / args.strategy, args.symbol)
        if blocked:
            sys.exit(blocked)
    # 讀數據之前先擋一次（不寫記錄）；真正的守衛與使用記錄在 run_backtest 裡，同一條路。
    holdout = overlaps_holdout(segs, start, end)
    if holdout and args.holdout:
        try:
            in_v2_lineage = requires_v2_holdout_receipt(
                args.symbol, args.strategy, metadata=_v2_strategy_metadata(args.strategy))
        except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
            sys.exit("兩輪制家族身份賬本無法核驗，拒絕讀取保留段")
        if in_v2_lineage:
            sys.exit("兩輪制家族不可使用一般 backtest --holdout；請使用 `fx screen-holdout FAMILY --symbol SYMBOL`")
    if holdout and not args.holdout:
        sys.exit(f"區間 {start} ~ {end} 與保留段重疊；確需使用請加 --holdout")

    strategy = REGISTRY[args.strategy](**dict(args.param or []))
    if rerun_audit is not None:
        expected_params = rerun_audit.get("effective_strategy_params")
        if not isinstance(expected_params, dict) or dict(getattr(strategy, "params", {}) or {}) != expected_params:
            sys.exit("策略 registry 參數預設已在確認後變更，請重新檢視重跑條件")
    freeze = _freeze_status(args.strategy, BUILTIN)
    if rerun_audit is not None:
        expected_freeze = rerun_audit.get("strategy_freeze")
        if freeze != expected_freeze:
            sys.exit("策略 registry 實作已在確認後變更，請重新檢視重跑條件")
    commission = getattr(args, "commission", None)
    trade_through = getattr(args, "trade_through", None)
    # Web requests capture their cost values before launch; omitted overrides mean
    # the corresponding data-cost/zero default, not a later settings-file value.
    cost_defaults = {} if os.environ.get("FX_WEB_BACKTEST") == "1" else bt
    floor_config = bt.get("spread_floor_pips", {})
    configured_floor = floor_config.get(args.symbol)
    is_web_backtest = os.environ.get("FX_WEB_BACKTEST") == "1"
    floor_override = getattr(args, "spread_floor", None)
    floor = None if is_web_backtest or getattr(args, "use_spread_floor", True) is False else (
        floor_override if floor_override is not None else configured_floor)
    cost = CostModel(args.cost or bt["cost_model"],
                     args.spread if args.spread is not None else cost_defaults.get("spread_pips"),
                     args.slippage if args.slippage is not None else bt.get("slippage_pips", 0.0),
                     commission_usd_per_lot=(commission if commission is not None
                                              else cost_defaults.get("commission_usd_per_lot", 0.0)),
                     trade_through_pips=(trade_through if trade_through is not None
                                         else cost_defaults.get("trade_through_pips", 0.0)),
                     spread_floor_pips=floor)
    if args.lots is not None:
        sizing = Sizing("fixed", lots=args.lots)
    elif args.risk is not None:
        sizing = Sizing("risk", risk_pct=args.risk)
    else:
        sizing = Sizing(bt["sizing"], lots=bt["lots"], risk_pct=bt["risk_pct"])
    spec = config.symbol(args.symbol)
    data_root = config.data_dir()

    initial_balance = bt["initial_balance"] if args.balance is None else args.balance
    if not math.isfinite(initial_balance) or initial_balance <= 0:
        sys.exit("初始資金必須為正")
    warmup_days = args.warmup_days if args.warmup_days is not None else bt["warmup_days"]
    if warmup_days < 0:
        sys.exit("暖機天數不能為負")
    warmup_warning = (rerun_audit or {}).get("warmup_warning", "")
    # 明確指定的天數也用於重現舊回測、工作站已釘住的行情快照。
    if args.warmup_days is None and args.strategy not in BUILTIN:
        from .stratgen.warmup import resolve
        plan = resolve(loader.STRATEGIES_DIR / args.strategy, start, warmup_days,
                       data_dir=data_root, symbol=args.symbol, variants=[getattr(strategy, "params", {})])
        warmup_days, warmup_warning = plan.days, plan.warning
        if warmup_warning:
            print(warmup_warning, flush=True)
    warm = start - pd.Timedelta(days=warmup_days)
    last = end - pd.Timedelta(minutes=1)
    years = range(warm.year, last.year + 1)
    t0 = datetime.now(timezone.utc)
    options = dict(symbol=args.symbol, spec=spec, timeframe=args.tf, start=start, end=end,
                   cost=cost, sizing=sizing, initial_balance=initial_balance, segments=segs)
    disk_market = getattr(args, "disk_market", None)
    if disk_market is not None:
        from .backtest.disk_market import run_disk_backtest
        input_identity = m1_file_identity(data_root, args.symbol, warm, end)
        t1 = t0
        res, m1_rows = run_disk_backtest(disk_market, data_root, strategy, warm=warm, **options)
        data_fingerprint = None
        import pyarrow as pa
        try:
            fingerprint = fingerprint_m1_parquet(data_root, args.symbol, warm, end)
            if (input_identity == m1_file_identity(data_root, args.symbol, warm, end)
                    and fingerprint["rows"] == m1_rows):
                data_fingerprint = fingerprint
        except (OSError, ValueError, pa.ArrowException):
            # Artifact execution has succeeded; evidence remains optional if a source
            # file was concurrently changed or cannot be read after the run.
            pass
    else:
        m1 = store.read_m1(data_root, args.symbol, years=years)
        if m1.empty:
            sys.exit(f"{args.symbol} 在 {list(years)} 年沒有 M1 數據")
        m1 = m1[(m1["time"] >= warm) & (m1["time"] + pd.Timedelta(minutes=1) <= end)].reset_index(drop=True)
        m1_rows = len(m1)
        data_fingerprint = None
        try:
            fingerprint = M1Fingerprint()
            fingerprint.update(m1)
            data_fingerprint = fingerprint.result()
        except (KeyError, TypeError, ValueError):
            # Lightweight callers and legacy integrations may supply partial frames.
            pass
        t1 = datetime.now(timezone.utc)
        res = run_backtest(m1, strategy, **options, holdout=HoldoutPass(args.strategy) if args.holdout else None)
    t2 = datetime.now(timezone.utc)
    run_id = f"{t0:%Y%m%d-%H%M%S}_{args.strategy}_{args.symbol}_{args.tf}"
    if args.tag:
        run_id += f"_{args.tag}"
    run_dir = config.path("runs_dir") / run_id
    from .stratgen.freeze import deps_sha256
    dependency_hash = deps_sha256()["combined"]
    entrypoint = getattr(args, "entrypoint", None)
    if entrypoint is None:
        entrypoint = os.environ.get("FX_ENTRYPOINT")
    if entrypoint is None:
        entrypoint = "web" if os.environ.get("FX_WEB_BACKTEST") == "1" else "cli"
    extra_params = {
        "run_id": run_id, "strategy_key": args.strategy, "tag": args.tag, "segment": args.segment, "holdout": holdout, "warmup_from": warm,
        "m1_rows": m1_rows, "load_seconds": (t1 - t0).total_seconds(), "strategy_freeze": freeze,
        "run_seconds": (t2 - t1).total_seconds(),
        "spread_floor_enabled": floor is not None,
        "commission_usd_per_lot": cost.commission_usd_per_lot,
        "trade_through_pips": cost.trade_through_pips,
        "spread_source": "data" if cost.mode == "data" else "fixed",
        "quote_digits": spec.get("digits"),
        "deps_sha256": dependency_hash,
        "balance_policy": BALANCE_POLICY,
        "pnl_units": ["USD", "pips"],
        "entrypoint": entrypoint,
        "day_boundary": f"{NY} {DAY_START_HOUR:02d}:00",
    }
    if rerun_audit is not None:
        extra_params["rerun_audit"] = rerun_audit
    if warmup_warning:
        extra_params["warmup_warning"] = warmup_warning
    declared_symbol = _declared_symbol(args.strategy, BUILTIN)
    if declared_symbol and declared_symbol != args.symbol:
        # 研究用跨品種試跑：照請求品種的規格執行，只在記錄上標明，策略本身的篩選／凍結狀態不受影響
        extra_params["cross_symbol"] = True
        extra_params["declared_symbol"] = declared_symbol
    if floor is not None:
        extra_params["spread_floor_pips"] = floor
    if data_fingerprint is not None:
        extra_params["data_fingerprint"] = data_fingerprint
    summary = write_run(run_dir, res, extra_params)
    if summary.get("balance_depletion"):
        print("模擬餘額已耗盡，已停止交易並保留實際虧損。")
    print(f"已寫 {run_dir}（讀數據 {(t1 - t0).total_seconds():.1f}s，回測 {(t2 - t1).total_seconds():.1f}s）")
    keys = ["n_trades", "win_rate", "payoff_ratio", "expectancy_pips", "expectancy_usd", "net_pnl_usd",
            "max_drawdown_usd", "max_drawdown_pct", "n_rejects"]
    for k in keys:
        print(f"  {k}: {summary.get(k)}")


def _freeze_status(key: str, builtin: dict) -> dict:
    """回測時記下策略的凍結狀態（寫進 params.json）。"""
    if key in builtin:
        module_path = inspect.getsourcefile(builtin[key])
        code_hash = None
        if module_path:
            try:
                code_hash = hashlib.sha256(Path(module_path).read_bytes()).hexdigest()
            except OSError:
                pass
        return {"status": "builtin", "label": "內置示例（不走凍結流程）", "version": None,
                "sheet_sha256": None, "code_sha256": code_hash}
    from .stratgen.freeze import freeze_status
    from .strategies import loader
    return freeze_status(loader.STRATEGIES_DIR / key)


def _declared_symbol(key: str, builtin: dict) -> str | None:
    """策略規則單宣告的品種；內置示例或讀不到規則單 ⟹ None（不標跨品種）。"""
    if key in builtin:
        return None
    from .strategies import loader
    sheet_path = loader.STRATEGIES_DIR / key / "規則單.md"
    try:
        from .stratgen.sheet import parse
        value = parse(sheet_path).info_value("品種")
    except Exception:                                  # 只用於標記；讀不到不影響回測本身
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _strategy_dir(code: str):
    from .strategies import loader
    if not loader.CODE_RE.fullmatch(code or ""):
        sys.exit(f"代號 {code!r} 不合法：只能用小寫英文、數字、底線，英文開頭")
    d = loader.STRATEGIES_DIR / code
    if not d.is_dir():
        sys.exit(f"找不到 strategies/{code}/")
    return d


def cmd_strategy_lint(args):
    from .stratgen.lint import lint, render, render_json
    rep = lint(_strategy_dir(args.code))
    print(render_json(rep) if args.json else render(rep))
    if not rep.ok:
        sys.exit(1)


def cmd_strategy_verify(args):
    from .stratgen.lint import lint, render
    from .stratgen.verify import VerifyRefused, render as vrender, verify
    d = _strategy_dir(args.code)
    rep = lint(d)
    if rep.errors:
        print(render(rep))
        sys.exit(f"lint 有 {len(rep.errors)} 個錯誤，校驗沒有往下跑")
    try:
        rec = verify(d, args.start, args.end, lint_report=rep)
    except VerifyRefused as e:
        sys.exit(f"校驗沒有運行：{e}")
    print(vrender(rec))
    print(f"已寫 {d / '校驗記錄.json'}")
    if not rec["passed"]:
        sys.exit(1)


def cmd_strategy_sample(args):
    from .stratgen.sample import sample
    from .stratgen.verify import VerifyRefused
    d = _strategy_dir(args.code)
    try:
        path = sample(d, args.n, args.start, args.end)
    except VerifyRefused as e:
        sys.exit(f"抽查沒有運行：{e}")
    print(f"已寫 {path}")


def cmd_strategy_freeze(args):
    from .stratgen.freeze import FreezeRefused, freeze
    d = _strategy_dir(args.code)
    try:
        rec = freeze(d)
    except FreezeRefused as e:
        lines = "\n".join(f"  - {r}" for r in e.args[0])
        sys.exit(f"不能凍結 {args.code}：\n{lines}")
    print(f"已凍結 {args.code} v{rec['version']}（{rec['date']}）；已寫 {d / '凍結.json'}，並更新規則單的狀態與凍結記錄")


def cmd_strategy_retune(args):
    from .stratgen.retune import RetuneRefused, parse_assignments, retune
    d = _strategy_dir(args.code)
    try:
        out = retune(d, parse_assignments(args.params), reason=args.reason, symbol=args.symbol,
                     expected_version=args.expected_version)
    except RetuneRefused as e:
        sys.exit(f"沒有升版 {args.code}：{e}")
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_tune_batch(args):
    from .operations.tune_batch import TuneBatchError, cli_main
    try:
        cli_main(args)
    except TuneBatchError as e:
        sys.exit(f"調優批次：{e}")


def cmd_strategy_list(args):
    from .stratgen.freeze import freeze_status
    from .strategies import BUILTIN, LOAD_ERRORS, REGISTRY, loader
    for k in sorted(REGISTRY):
        st = "內置示例" if k in BUILTIN else freeze_status(loader.STRATEGIES_DIR / k)["label"]
        print(f"  {k}：{st}")
    root = loader.STRATEGIES_DIR
    drafts = sorted(p.name for p in root.iterdir() if p.is_dir() and not (p / "strategy.py").exists()
                    and (p / "規則單.md").exists()) if root.is_dir() else []
    for k in drafts:
        print(f"  {k}：只有規則單，還沒有實現")
    for k, why in sorted(LOAD_ERRORS.items()):
        print(f"  {k}：加載失敗——{why}")


def cmd_screen(args):
    from .screen.core import ScreenRefused, render
    from .screen.entry import run_screen_request
    from .strategies import loader
    if bool(args.code) == bool(args.all):
        sys.exit("給一個策略代號，或用 --all 篩選全部已凍結策略（二者擇一）")
    if args.workers is not None and args.workers < 1:
        sys.exit("--workers 至少為 1")
    root = loader.STRATEGIES_DIR
    if args.all:
        dirs = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))
                      and ((p / "strategy.py").is_file() or (p / "規則單.md").is_file()))
    else:
        dirs = [_strategy_dir(args.code)]
    try:
        out = run_screen_request(
            dirs, workers=args.workers, rerun=args.rerun, tune_only=args.tune_only,
            no_pregate=getattr(args, "no_pregate", False), all_strategies=args.all,
            summary_dir=root, submission_snapshot_file=getattr(args, "submission_snapshot_file", None),
            submission_snapshot_file_sha256=getattr(args, "submission_snapshot_file_sha256", None),
            submission_request_id=getattr(args, "submission_request_id", None))
    except ScreenRefused as e:
        sys.exit(f"篩選沒有運行：{e}")
    for code, why in sorted(out["refused"].items()):
        print(f"拒絕篩選 {why}")
    for code, verdict in sorted(out.get("skipped", {}).items()):
        if getattr(args, "submission_snapshot_file", None) and getattr(args, "submission_request_id", None):
            payload = {"request_id": args.submission_request_id, "code": code,
                       "version": verdict.get("version"), "sheet_sha256": verdict.get("sheet_sha256"),
                       "code_sha256": verdict.get("code_sha256"),
                       "reason": verdict.get("reason", verdict.get("message", "pregate low"))}
            print("SCREEN_PREGATE_SKIPPED " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    for code, rec in sorted(out["records"].items()):
        print(render(rec))
        if not args.tune_only:
            print(f"  已寫 strategies/{code}/篩選記錄.json")
    if out["summary"] is not None:
        print("相關性之後保留：" + ("、".join(out["summary"]["survivors"]) or "無"))
        print("已寫 strategies/_篩選總表.json")
    if not args.all and out["refused"]:
        sys.exit(1)


def cmd_screen_holdout(args):
    """The family service owns qualification, reservation, data access, and backtest authorization."""
    from .screen.v2_second_round import run_family

    try:
        result = run_family(args.family, symbol=args.symbol)
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"第二輪未執行：{exc}")
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_holdout_cost(args):
    """保留段成本快照：status 只讀不寫；freeze 以「現在 − 15 分鐘」所在整點為截止，每個必需桶都有某一級值才寫一次。"""
    from .data import config as data_config
    from .screen import holdout_cost as hc

    live_dir = data_config.ROOT / data_config.settings()["bridge"]["live_dir"]
    store = hc.default_store()
    try:
        existing = hc.active_profile(store)
    except hc.HoldoutCostError:
        existing = None
    if existing is not None:
        sha, profile = existing
        print(json.dumps({"frozen": True, "model_id": profile["model_id"], "profile_sha256": sha,
                          "cutoff_utc": profile["cutoff_utc"], "tier_counts": profile.get("tier_counts")},
                         ensure_ascii=False, indent=2))
        return
    cutoff = hc.proposed_cutoff()
    real, demo = hc.read_frames(live_dir, end=cutoff)
    report = hc.readiness(real, data_config.symbols(), demo_frames=demo, cutoff=cutoff)
    if args.action == "status" or not report["ready"]:
        print(json.dumps({"frozen": False, **report}, ensure_ascii=False, indent=2))
        if args.action == "freeze" and not report["ready"]:
            sys.exit(f"保留段成本快照未凍結：{report.get('error')}")
        return
    profile = hc.build_profile(real, data_config.symbols(), cutoff=cutoff, demo_frames=demo)
    sha, path = hc.freeze(profile, store)
    print(json.dumps({"frozen": True, "profile_sha256": sha, "path": str(path),
                      "cutoff_utc": profile["cutoff_utc"], "tier_counts": profile["tier_counts"]},
                     ensure_ascii=False, indent=2))


def cmd_screen_upgrade(args):
    """Persist the family's upgrade intent before the strategy is edited."""
    from .screen.v2_upgrade import declare_upgrade

    try:
        result = declare_upgrade(_strategy_dir(args.code), symbol=args.symbol,
                                 rationale=args.reason, tested_variant=args.variant,
                                 version_id=args.version_id, change_category=args.change_category)
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"升版意圖未登記：{exc}")
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    print("請先提交升級理由文件，再開始修改策略或重新凍結。")


def cmd_research(args):
    from .web.research_service import serve
    serve()


def cmd_genflow(args):
    from .genflow.service import serve
    serve()


def cmd_serve(args):
    from .web.server import serve

    port = args.port if args.port is not None else int((config.settings().get("console") or {}).get("port", 8801))
    if port == 8770:
        sys.exit("8770 端口留給別的服務，請換一個")
    serve(port)


def cmd_bridge(args):
    action = args.action or "run"
    if action == "run":
        from .bridge.httpd import serve as bserve
        bserve(bind=args.bind, port=args.port)
    elif action == "status":
        from .bridge.httpd import paths_from_settings
        from .bridge.status import load_view, render_text
        _, state = paths_from_settings(config.settings(), config.ROOT)
        print(render_text(load_view(state, config.symbols())))
    else:
        from .bridge.simcli import run_sim
        run_sim(args)


def cmd_selector(args):
    from .selector.stability import render, report
    if args.k < 1:
        raise SystemExit("k 必須是正整數")
    try:
        rep = report(config.ROOT, include_failed=args.all, k=args.k, symbol=args.symbol)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.symbol and args.symbol not in rep["symbols"]:
        raise SystemExit("找不到該品種的篩選記錄")
    print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json else render(rep))


def main(argv=None):
    p = argparse.ArgumentParser(prog="fx")
    sub = p.add_subparsers(dest="cmd", required=True)
    from .regime.cli_all_versions import register as register_regime_cli
    register_regime_cli(sub)
    from .diag.state_overview import add_args as add_diag_args
    add_diag_args(sub.add_parser("diag", help="唯讀診斷"))
    dp = sub.add_parser("data", help="數據分析工具")
    dsub = dp.add_subparsers(dest="data_cmd", required=True)
    sr = dsub.add_parser("spread-report", help="比較 M1 歷史與實時點差")
    sr.add_argument("--symbol", required=True)
    sr.add_argument("--years", nargs="+", type=int, help="UTC 年份；預設為所有可用年份")
    sr.add_argument("--live-source", help="限定實時數據來源")
    sr.add_argument("--out", default="reports/spread", help="報告輸出目錄")
    sr.set_defaults(func=cmd_spread_report)
    for name, fn in [("import-archive", cmd_import_archive), ("fetch-oanda", cmd_fetch_oanda),
                     ("build-derived", cmd_build_derived), ("quality-report", cmd_quality_report)]:
        sp = sub.add_parser(name)
        scope = {"import-archive": "離線包全部品種，僅補缺失年度", "quality-report": "所有已管理的歷史品種"}
        sp.add_argument("--symbols", nargs="*", help="預設為" + scope.get(name, " symbols.yaml 全部品種"))
        sp.set_defaults(func=fn)
        if name == "import-archive":
            sp.add_argument("--years", nargs="*", type=int)
        if name == "quality-report":
            sp.add_argument("--gap-minutes", type=int)
    bp = sub.add_parser("backtest", help="單管道回測，輸出到 runs/<run_id>/")
    bp.set_defaults(func=cmd_backtest)
    bp.add_argument("--strategy", default="ma_cross")
    bp.add_argument("--symbol", default="EURUSD")
    bp.add_argument("--tf", default="M15", help="判定週期")
    bp.add_argument("--segment", choices=["tune", "validate", "holdout"])
    bp.add_argument("--start", help="UTC，含")
    bp.add_argument("--end", help="UTC，不含")
    bp.add_argument("--holdout", action="store_true", help="允許使用保留段（會記入 holdout_usage.log）")
    bp.add_argument("--cost", choices=["data", "fixed"])
    bp.add_argument("--spread", type=float, help="fixed 成本模型的點差（點）")
    bp.add_argument("--spread-floor", type=float, help="data 成本模型的最低點差（點），覆蓋 backtest.spread_floor_pips")
    bp.add_argument("--slippage", type=float, help="滑點（點）")
    bp.add_argument("--commission", type=float, help="每手佣金（美元；往返合計）")
    bp.add_argument("--trade-through", type=float, help="限價單與止盈觸發所需的額外穿價幅度（點）")
    g = bp.add_mutually_exclusive_group()
    g.add_argument("--lots", type=float, help="固定手數")
    g.add_argument("--risk", type=float, help="每筆風險佔權益的百分比")
    bp.add_argument("--balance", type=float, help="初始資金（美元）")
    bp.add_argument("--warmup-days", type=int)
    bp.add_argument("--param", type=_param, action="append", help="策略參數 名=值，可重複")
    bp.add_argument("--tag", help="附加在 run_id 末尾的標記（字母、數字、連字號），避免同秒重名")
    sp = sub.add_parser("strategy", help="策略生成流程：lint / verify / sample / freeze / list")
    ssub = sp.add_subparsers(dest="action", required=True)
    x = ssub.add_parser("lint", help="查規則單＋靜態查 strategy.py")
    x.add_argument("code")
    x.add_argument("--json", action="store_true", help="輸出機器可讀的 JSON")
    x.set_defaults(func=cmd_strategy_lint)
    for name, fn, hp in (("verify", cmd_strategy_verify, "動態查實現：截斷、重跑、成交、參數兩端"),
                         ("sample", cmd_strategy_sample, "抽幾筆成交寫成 md，供手工核對")):
        x = ssub.add_parser(name, help=hp)
        x.add_argument("code")
        x.add_argument("--start", help="UTC，含；默認 2019-01-01，須在調參段內")
        x.add_argument("--end", help="UTC，不含；默認 2019-07-01，須在調參段內")
        if name == "sample":
            x.add_argument("--n", type=int, default=5, help="抽幾筆（默認 5）")
        x.set_defaults(func=fn)
    x = ssub.add_parser("freeze", help="凍結：寫凍結.json 並更新規則單")
    x.add_argument("code")
    x.set_defaults(func=cmd_strategy_freeze)
    x = ssub.add_parser("retune", help="把調參段選出的參數凍結為新版本（只改預設值；先登記並提交升版理由）")
    x.add_argument("code")
    x.add_argument("--params", nargs="+", required=True, metavar="名=值", help="新的參數預設值")
    x.add_argument("--reason", required=True, help="升版理由（寫進升版理由文件與裁定記錄）")
    x.add_argument("--symbol", help="家族所屬品種；默認取規則單的品種")
    x.add_argument("--expected-version", type=int, help="目前應為的凍結版本；不符就拒絕")
    x.set_defaults(func=cmd_strategy_retune)
    x = ssub.add_parser("list", help="列出策略與凍結狀態、加載失敗原因")
    x.set_defaults(func=cmd_strategy_list)
    sc = sub.add_parser("screen", help="按提交時固定的篩選規則檢查已凍結策略")
    sc.add_argument("code", nargs="?", help="策略代號")
    sc.add_argument("--all", action="store_true", help="篩選 strategies/ 下全部策略，並做相關性")
    sc.add_argument("--rerun", action="store_true", help="同一凍結版本也重跑驗證段（會再記一行使用記錄）")
    sc.add_argument("--tune-only", action="store_true", help="只跑調參段四道門，結果輸出到終端，不寫正式篩選記錄")
    sc.add_argument("--workers", type=int, help="並行進程數（默認 settings.yaml 的 screen.workers）")
    sc.add_argument("--no-pregate", action="store_true", help="停用預檢門檻（仍需符合正式篩選門檻）")
    sc.add_argument("--_submission-snapshot-file", dest="submission_snapshot_file", help=argparse.SUPPRESS)
    sc.add_argument("--_submission-snapshot-file-sha256", dest="submission_snapshot_file_sha256", help=argparse.SUPPRESS)
    sc.add_argument("--_submission-request-id", dest="submission_request_id", help=argparse.SUPPRESS)
    sc.set_defaults(func=cmd_screen)
    from .screen.diagnose import command as screen_diagnose
    diagnosis = sub.add_parser("screen-diagnose", help="唯讀首輪落選歸因與凍結後未篩名單")
    diagnosis.add_argument("--json", action="store_true", help="輸出 JSON")
    diagnosis.set_defaults(func=screen_diagnose)
    ho = sub.add_parser("screen-holdout", help="按家族資格檢查並執行唯一一次第二輪保留段驗證")
    ho.add_argument("family", help="兩輪制家族代號")
    ho.add_argument("--symbol", required=True, help="家族所屬品種，例如 EURUSD")
    ho.set_defaults(func=cmd_screen_holdout)
    hcp = sub.add_parser("holdout-cost", help="保留段成本快照（Real03 UTC 星期×小時點差，缺桶照斷檔規則 v2 回退）：status 只看不寫，freeze 凍結一次")
    hcp.add_argument("action", choices=["status", "freeze"])
    hcp.set_defaults(func=cmd_holdout_cost)
    up = sub.add_parser("screen-upgrade", help="在修改策略前登記兩輪制升版理由與測試變體")
    up.add_argument("code", help="目前已凍結且已登記兩輪制的策略代號")
    up.add_argument("--symbol", required=True, help="家族所屬品種，例如 EURUSD")
    up.add_argument("--reason", required=True, help="本次升版理由；不得依回測結果選參數")
    up.add_argument("--variant", required=True, help="事前記錄的測試變體")
    up.add_argument("--version-id", help="預定新版本ID；默認為同策略下一個凍結版本")
    up.add_argument("--change-category", choices=("implementation_fidelity", "cost_or_lot_risk_control",
                                                     "engine_capability", "rule_parameter_adjustment"),
                    default="implementation_fidelity", help="變更類別：實作一致性、成本/倉位風險、引擎能力或規則/參數調整")
    up.set_defaults(func=cmd_screen_upgrade)
    tb = sub.add_parser("tune-batch", help="B 類調優批次：按已提交的清單跑高原選參、升版凍結並送篩")
    tb.add_argument("action", choices=("run", "status", "pause"))
    tb.add_argument("manifest", help="已提交進倉庫的批次清單 JSON")
    tb.add_argument("--state-dir", help="檢查點目錄；默認 .cache/tune-batch/<清單雜湊前 12 位>/")
    tb.add_argument("--base-url", default="http://127.0.0.1:8801", help="分析平台地址（提交調優與篩選）")
    tb.add_argument("--poll-seconds", type=float, default=30.0)
    tb.add_argument("--once", action="store_true", help="只推進一輪就退出（排查用）")
    tb.add_argument("--screen-worker", default="auto",
                    help="送篩選的工作站：auto（默認）、local 或已登記工作站代號；網絡不穩時用 local")
    tb.add_argument("--workers", help="臨時覆蓋清單的調優工作站（逗號分隔，如 local）；只改在哪跑，不改參數與判定")
    tb.set_defaults(func=cmd_tune_batch)
    vp = sub.add_parser("serve", help="啟動分析平台（只綁 127.0.0.1）")
    vp.set_defaults(func=cmd_serve)
    research = sub.add_parser("research", help="研究派工服務")
    research.add_subparsers(required=True).add_parser("serve").set_defaults(func=cmd_research)
    generation = sub.add_parser("genflow", help="策略生成與收件服務")
    generation.add_subparsers(required=True).add_parser("serve").set_defaults(func=cmd_genflow)
    vp.add_argument("--port", type=int, help="覆蓋 settings.yaml 的 console.port")
    br = sub.add_parser("bridge", help="MT4 橋接接收端：bridge（啟動）| bridge status | bridge sim")
    br.set_defaults(func=cmd_bridge, action=None, bind=None, port=None)
    bsub = br.add_subparsers(dest="action")
    x = bsub.add_parser("run", help="啟動接收端（默認）")
    x.add_argument("--bind", help="覆蓋 settings.yaml 的 bridge.bind")
    x.add_argument("--port", type=int, help="覆蓋 settings.yaml 的 bridge.port")
    bsub.add_parser("status", help="打印接收端狀態")
    from .bridge.simcli import add_sim_args
    add_sim_args(bsub.add_parser("sim", help="模擬 EA：用 2023 年及以前的歷史 M1 按協議重放"))
    from .shadow.cli import add_args as add_shadow_args
    add_shadow_args(sub.add_parser("shadow", help="影子運行：模擬成交、獨立賬本與重放對照"))
    from .risk.cli import add_args as add_risk_args
    add_risk_args(sub.add_parser("risk", help="組合模擬帳戶：限額、狀態與重放對照"))
    from .live.cli import add_args as add_live_args
    add_live_args(sub.add_parser("live", help="實盤並軌（只記不送）：fx live fxnext run|status"))
    from .live.package_cmd import add_args as add_package_args, command as package_command
    pkg = sub.add_parser("package", help="策略包（E3）：keygen | draft | approve | push | rollback | status")
    add_package_args(pkg)
    pkg.set_defaults(func=package_command)
    from .edge.cli import add_args as add_edge_args
    add_edge_args(sub.add_parser("edge", help="工作站自治執行器（E1）：run | status | outbox follow/verify | pull"))
    from .master.cli import add_args as add_master_args
    add_master_args(sub.add_parser("master", help="主 K 線：所有來源合併的不可變 M1（build|status|verify|compare|shadow-parity）"))
    se = sub.add_parser("selector", help="選策略研究（唯讀）：穩定度優先排序與前向檢驗")
    ssel = se.add_subparsers(dest="selector_cmd", required=True)
    x = ssel.add_parser("stability", help="多年穩定度 + 低相關排序，附 walk-forward 檢驗")
    x.add_argument("--all", action="store_true", help="研究模式：含未通過第一輪的策略（僅供檢驗方法）")
    x.add_argument("--k", type=int, default=3, help="選幾個（默認 3）")
    x.add_argument("--symbol", type=str.upper, help="只比較指定品種，例如 EURUSD")
    x.add_argument("--json", action="store_true", help="輸出 JSON")
    x.set_defaults(func=cmd_selector)
    from .selector.rotation import add_args as add_rotation
    add_rotation(ssel.add_parser("rotation", help="按指定參數唯讀試算同品種影子輪換"))
    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
