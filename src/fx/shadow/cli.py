"""Command-line entry points for the shadow runner and its read-only ledger."""
from __future__ import annotations

import fcntl
import json
import math
import os
import signal
import sqlite3
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import pandas as pd

from ..backtest import CostModel, Sizing
from ..bridge.httpd import paths_from_settings
from ..bridge.livestore import LiveStore
from ..data import config
from .assignments import read_assignments
from .edge_apply import RegistryError as EdgeRegistryError, edge_owned, read_registry as read_edge_registry
from .edge_apply import tick_lock as edge_tick_lock
from .hosts import load_hosts
from ..live.recorder import TargetRecorder, targets_root
from .runner import BrokerEmpty, Pipeline, journal_for, journal_root, journals, load_closures, reconcile, register


def add_args(parser):
    from . import overlap
    commands = parser.add_subparsers(dest="shadow_action", required=True)
    overlap.add_args(commands.add_parser("overlap", help="比較影子管道的共同時段"))
    add = commands.add_parser("add", help="啟用一條已凍結策略的影子管道")
    add.add_argument("name", metavar="管道代號")
    add.add_argument("--strategy", required=True, help="已凍結策略代號")
    add.add_argument("--source", required=True, help="實時數據頁顯示的來源代號")
    add.add_argument("--simulated", action="store_true", help="把管道標記為模擬行情")
    add.add_argument("--balance", type=float, help="每管道初始模擬資金（美元）")
    add.add_argument("--slippage", type=float, help="滑點（點）")
    add.add_argument("--warmup-days", type=int, help="從同一行情來源取多少天暖機")
    sizing = add.add_mutually_exclusive_group()
    sizing.add_argument("--lots", type=float, help="固定手數")
    sizing.add_argument("--risk", type=float, help="每筆風險佔權益的百分比")
    run = commands.add_parser("run", help="處理新行情並更新影子賬本")
    run.add_argument("--once", action="store_true", help="處理一輪後退出")
    run.add_argument("--poll-seconds", type=float, default=5)
    status = commands.add_parser("status", help="查看管道狀態或指定管道的完整賬本")
    status.add_argument("name", nargs="?")
    compare = commands.add_parser("compare", help="重放已記錄行情，逐筆對照影子賬本")
    compare.add_argument("name")
    commands.add_parser("auto-enroll", help="立即掃描一次：把通過篩選的已凍結策略自動加入影子運行")
    deploy = commands.add_parser("deploy-worker", help="經 SSH 安裝 Windows 影子工作程式")
    deploy.add_argument("worker")
    deploy.add_argument("--runtime", required=True, type=Path, help="Python 3.14 Windows 嵌入版 ZIP")
    deploy.add_argument("--wheels", required=True, type=Path, help="Windows 對應 wheel 目錄")
    from .edge_cmd import add_args as add_edge_args
    add_edge_args(commands.add_parser("edge", help="影子上工作站（E2）：seed | retire | status"))
    parser.set_defaults(func=command)


def _add(args, root, settings):
    from ..strategies.loader import CODE_RE, STRATEGIES_DIR
    from ..stratgen.sheet import SHEET_NAME, parse

    bt = settings["backtest"]
    if not CODE_RE.fullmatch(args.strategy):
        raise ValueError("策略代號不合法")
    if args.lots is not None:
        sizing = Sizing("fixed", lots=args.lots)
    elif args.risk is not None:
        sizing = Sizing("risk", risk_pct=args.risk)
    else:
        sizing = Sizing(bt["sizing"], lots=bt["lots"], risk_pct=bt["risk_pct"])
    slippage = args.slippage if args.slippage is not None else bt.get("slippage_pips", 0)
    floor_cfg = bt.get("spread_floor_pips", {})
    floor = None
    if floor_cfg:
        symbol = parse(STRATEGIES_DIR / args.strategy / SHEET_NAME).info_value("品種")
        floor = floor_cfg.get(symbol)
    balance = args.balance if args.balance is not None else bt["initial_balance"]
    warmup = args.warmup_days if args.warmup_days is not None else bt["warmup_days"]
    journal = register(root, args.name, STRATEGIES_DIR / args.strategy, args.source, symbols=config.symbols(),
                       cost=CostModel(bt["cost_model"], bt.get("spread_pips"), slippage,
                                      commission_usd_per_lot=bt.get("commission_usd_per_lot", 0.0),
                                      trade_through_pips=bt.get("trade_through_pips", 0.0),
                                      spread_floor_pips=floor), sizing=sizing,
                       initial_balance=balance, warmup_days=warmup, simulated=args.simulated,
                       source_digits=(settings.get("shadow") or {}).get("source_digits", {}))
    saved, _ = journal.info()
    print(f"{args.name} 已啟用（{saved['strategy']} v{saved['version']}，起點 {saved['start']}）")


def _journal_intersects_gap(cfg, gate, now) -> bool:
    """Whether this journal's full startup/warmup interval touches the fixed gap.

    Do not infer safety from the current cursor: recovery reconstructs a pipeline
    from its saved market snapshot, and a fresh pipeline reads its full warmup.
    If the interval cannot be established, fail closed for a protected symbol.
    """
    from .feed import GapSpreadReleaseGate, _utc
    if cfg.get("symbol") not in GapSpreadReleaseGate.protected_symbols:
        return False
    try:
        from ..bridge.hourly_spread import load_profile_config
        policy, _ = load_profile_config(getattr(gate, "config_path", None))
        gap_start = _utc(policy["gap_start_utc"])
        gap_end = _utc(policy["gap_end_exclusive_utc"])
        start = _utc(cfg["start"]) - pd.Timedelta(days=int(cfg["warmup_days"]))
        end = _utc(now).floor("min")
        return start < gap_end and end > gap_start
    except Exception:
        return True


def _advance_served_master(live) -> list[str]:
    """推進主 K 線中所有服務中的品種（live 不是主 K 線包裝、或沒開 build_in_readers ⟹ 什麼都不做）。"""
    policy = getattr(live, "policy", None)
    if getattr(live, "builder", None) is None or not isinstance(policy, dict):
        return []
    done = []
    for symbol, on in (policy.get("serve") or {}).items():
        if on:
            live._build(symbol)
            done.append(symbol)
    return done


def _run(root, live, *, once, poll_seconds, closures, delay_s, hosts=None, broker_empty=None, routes=None,
         gap_release_gate=None, incremental_bars=False, incremental_bars_audit_every=0, targets=None,
         edge_apply=None, package_mirror=None, enrollment=None):
    if not math.isfinite(poll_seconds) or poll_seconds <= 0:
        raise ValueError("輪詢間隔須為正數")
    root.mkdir(parents=True, exist_ok=True)
    workers = {}
    last_gate_message = None
    release_coordinator = None
    stop_requested = threading.Event()
    profile_pending = False
    replay_pending = False
    replay_targets = set()
    from .continuation import GapReplayRelease
    failover_symbols = {symbol for symbol, route in (routes or {}).items()
                        if route.get("enabled") and route.get("mode") == "failover"}
    replay_symbols = tuple(symbol for symbol in GapReplayRelease.protected_symbols
                           if symbol not in failover_symbols)
    fixed_targets = set(GapReplayRelease.pipeline_ids_for_symbols(replay_symbols))
    with (root / ".runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("此影子賬本目錄已有運行程序") from None
        if not once:
            print(f"影子運行已啟動，賬本位於 {root}", flush=True)
        previous = signal.signal(signal.SIGTERM, lambda *_: stop_requested.set())
        previous_int = signal.signal(signal.SIGINT, lambda *_: stop_requested.set())
        try:
            while not stop_requested.is_set():
                if enrollment is not None:
                    enrollment.tick()
                failed = False
                profile_pending = False
                replay_pending = False
                replay_targets = set(fixed_targets)
                pending_reasons = []
                if gap_release_gate is not None and replay_symbols:
                    try:
                        gate_report = gap_release_gate.evaluate()
                        if not gate_report.get("ready"):
                            profile_pending = True
                            pending_reasons.append(_gap_wait_reason(gate_report))
                            missing_signature = tuple((symbol, tuple(sorted(report.get("missing_buckets", []))))
                                                      for symbol, report in sorted(gate_report.get("symbols", {}).items()))
                            signature = ("buckets_missing", gate_report.get("error"), missing_signature)
                            if signature != last_gate_message:
                                counts = []
                                for symbol, report in sorted(gate_report.get("symbols", {}).items()):
                                    required = int(report.get("required_bucket_count", 0))
                                    covered = int(report.get("covered_bucket_count", 0))
                                    counts.append(f"{symbol} {covered}/{required} 桶足額")
                                summary = "；".join(counts) or str(gate_report.get("error", "配置檢查失敗"))
                                if set(replay_symbols) == set(GapReplayRelease.protected_symbols):
                                    message = "影子管道暫停：Real03 斷檔點差樣本桶尚未全部足額；此輪不接觸正式賬本狀態。"
                                else:
                                    message = "影子管道等待：Real03 斷檔點差樣本桶尚未全部足額；failover 管道仍會按路由處理。"
                                print(message + summary, file=sys.stderr, flush=True)
                                last_gate_message = signature
                        else:
                            profile_sha = gate_report.get("profile_sha256")
                            if not profile_sha:
                                raise ValueError("ready profile has no sha256")
                            if release_coordinator is None or release_coordinator.profile_sha256 != profile_sha:
                                release_coordinator = GapReplayRelease(profile_sha, symbols=replay_symbols)
                            replay_targets = set(release_coordinator.target_pipeline_ids)
                            with _shadow_write_lease("shadow-release", root) as lease_id, \
                                    _journaled(root, release_coordinator.target_pipeline_ids,
                                               "shadow-release", lease_id, "gap-replay",
                                               {"profile_sha256": profile_sha,
                                                "receipt": str(release_coordinator.path)}):
                                replay_state = release_coordinator.advance(
                                    root, live, workers, closures=closures, delay_s=delay_s,
                                    broker_empty=broker_empty,
                                    incremental_bars=incremental_bars,
                                    incremental_bars_audit_every=incremental_bars_audit_every,
                                    attempt_at=pd.Timestamp.now(tz="UTC").floor("min"))
                            if replay_state.get("state") != "complete":
                                replay_pending = True
                                state_name = replay_state.get("state", "unknown")
                                pending_reasons.append(
                                    replay_state.get("error") or f"接續重放狀態：{state_name}")
                                if state_name in {"missing_ledgers", "precompare_failed", "backup_failed",
                                                  "postcompare_failed", "halted"}:
                                    failed = True
                                progress = replay_state.get("pipelines", {})
                                caught = sum(item.get("state") == "caught_up" for item in progress.values())
                                signature = ("replay", state_name, caught, replay_state.get("error"),
                                             tuple(replay_state.get("missing_pipeline_ids", ())))
                                if signature != last_gate_message:
                                    detail = replay_state.get("error") or (
                                        f"{caught}/{len(release_coordinator.target_pipeline_ids)} 本已到達固定截止")
                                    print(f"影子管道暫停：一次性接續重放 {state_name}；{detail}",
                                          file=sys.stderr, flush=True)
                                    last_gate_message = signature
                            else:
                                if last_gate_message is not None:
                                    if len(release_coordinator.target_pipeline_ids) == len(GapReplayRelease.target_pipeline_ids):
                                        message = "四本接續帳已通過重放後 compare，影子管道恢復日常更新。"
                                    else:
                                        message = (f"{len(release_coordinator.target_pipeline_ids)} 本接續帳已通過重放後 compare，"
                                                   "影子管道恢復日常更新。")
                                    print(message, flush=True)
                                last_gate_message = None
                    except Exception as exc:
                        from ..operations.admission import AdmissionClosed
                        if isinstance(exc, AdmissionClosed):
                            stop_requested.set()
                            break
                        profile_pending = True
                        failed = True
                        message = f"{type(exc).__name__}: {exc}"
                        pending_reasons.append(f"點差樣本檢查待完成：{message}")
                        signature = ("gate_error", message)
                        if signature != last_gate_message:
                            if set(replay_symbols) == set(GapReplayRelease.protected_symbols):
                                notice = "影子管道暫停：Real03 樣本桶檢查失敗；此輪不接觸正式賬本狀態。"
                            else:
                                notice = "影子管道等待：Real03 樣本桶檢查失敗；failover 管道仍會按路由處理。"
                            print(notice + message, file=sys.stderr, flush=True)
                            last_gate_message = signature
                assignments = read_assignments(root) if hosts else {}
                skipped_pipeline_ids = []
                # E2：登記在 _edge.json、交接中或權威在工作站的管道 Mac 不推進。登記檔讀不懂 ⟹ 本輪一條都不推
                # （不知道哪條歸工作站，推了可能兩邊同時寫）。沒有登記檔 ⟹ 與以前完全相同。
                try:
                    edge_registry = read_edge_registry(root)
                except EdgeRegistryError as exc:
                    edge_registry = None
                    failed = True
                    pending_reasons.append(f"工作站影子登記檔讀不懂，本輪不推進任何管道：{exc}")
                    print(f"影子管道暫停：{exc}", file=sys.stderr, flush=True)
                for journal in (journals(root) if edge_registry is not None else ()):
                    if stop_requested.is_set():
                        break
                    name = journal.directory.name
                    if edge_owned(edge_registry.get(name)):
                        _release_edge_worker(workers, name)
                        pending_reasons.append(f"{name}：帳本由工作站推進（{edge_registry[name]['host']}）")
                        continue
                    pipeline_config, current_status = journal.info()
                    from .execution import IncrementalAuditError
                    if str(current_status.get("error", "")).startswith(IncrementalAuditError.PREFIX):
                        failed = True
                        skipped_pipeline_ids.append(name)
                        pending_reasons.append(f"{name}：增量等價稽核失敗，已停止此管道")
                        continue
                    route = (routes or {}).get(pipeline_config.get("symbol"))
                    needs_unready_gap = (profile_pending
                                         and pipeline_config.get("symbol") not in failover_symbols
                                         and _journal_intersects_gap(
                                             pipeline_config, gap_release_gate, pd.Timestamp.now(tz="UTC")))
                    protected_replay_target = (name in replay_targets
                                               and pipeline_config.get("symbol") not in failover_symbols)
                    if (needs_unready_gap or (profile_pending and protected_replay_target)
                            or (replay_pending and protected_replay_target)
                            or (route and route.get("mode") == "paused")):
                        skipped_pipeline_ids.append(name)
                        if route and route.get("mode") == "paused":
                            pending_reasons.append(f"{name}：來源路由暫停")
                        elif needs_unready_gap:
                            pending_reasons.append(f"{name}：暖機區間與未完成點差樣本重疊")
                        else:
                            pending_reasons.append(f"{name}：等待固定接續重放")
                        continue
                    host = (hosts or {}).get(assignments.get(name))
                    if (route and route.get("enabled") and route.get("only_local")
                            and (route.get("mode") != "failover" or route["primary"] == pipeline_config["source"])):
                        host = None
                    if host is not None and not host.enabled:
                        host = None
                    # 與 `fx shadow edge seed` 互斥：seed 拿著這把鎖做快照時本輪不推；拿到鎖後再看一次登記。
                    with edge_tick_lock(root, name) as held:
                        if not held or _edge_owned_now(root, name):
                            _release_edge_worker(workers, name)
                            pending_reasons.append(f"{name}：工作站交接中，本輪不推進")
                            continue
                        try:
                            if name in workers and workers[name].host != host:
                                workers.pop(name).close()
                            if name not in workers:
                                workers[name] = Pipeline(journal, live, closures=closures, delay_s=delay_s, host=host,
                                                         broker_empty=broker_empty, incremental_bars=incremental_bars,
                                                         incremental_bars_audit_every=incremental_bars_audit_every,
                                                         targets=targets)
                            elif targets is not None and getattr(workers[name], "targets", None) is None:
                                # 接續重放建的 worker 不記目標；回到日常更新時接上，並立刻按已提交狀態補記一份
                                # （與新建 Pipeline 時同一步：崩潰後那一份不必等到下一次提交）。
                                workers[name].targets = targets
                                record = getattr(workers[name], "_record_targets", None)
                                if callable(record):
                                    record()
                            with _shadow_write_lease(f"shadow-tick:{name}", root) as lease_id, \
                                    _journaled(root, (name,), f"shadow-tick:{name}", lease_id, "tick"):
                                workers[name].tick()
                        except Exception as exc:
                            from ..operations.admission import AdmissionClosed
                            if isinstance(exc, AdmissionClosed):
                                stop_requested.set()
                                break
                            worker = workers.pop(name, None)
                            if worker is not None:
                                worker.close()
                            failed = True
                            message = f"{type(exc).__name__}: {exc}"
                            try:
                                # The tick lease has already unwound before we get
                                # here. Reacquire before writing an error state so a
                                # concurrent quiesce cannot leave an unlocked journal
                                # mutation behind.
                                with _shadow_write_lease(f"shadow-error:{name}", root) as lease_id, \
                                        _journaled(root, (name,), f"shadow-error:{name}", lease_id,
                                                   "error-status"):
                                    _, status = journal.info()
                                    from .execution import IncrementalAuditError
                                    if str(status.get("error", "")).startswith(IncrementalAuditError.PREFIX):
                                        print(f"{name}：{status['error']}", file=sys.stderr, flush=True)
                                    elif status.get("error") != message:
                                        journal.set_status({**status, "state": "error", "error": message})
                                        print(f"{name}：{message}", file=sys.stderr, flush=True)
                            except Exception as storage_error:
                                from ..operations.admission import AdmissionClosed
                                if isinstance(storage_error, AdmissionClosed):
                                    stop_requested.set()
                                    break
                                print(f"{name}：{message}（{storage_error}）", file=sys.stderr, flush=True)
                if edge_apply is not None and edge_registry and not stop_requested.is_set():
                    try:
                        edge_apply.run_once(edge_registry)
                    except Exception as exc:
                        from ..operations.admission import AdmissionClosed
                        if isinstance(exc, AdmissionClosed):
                            stop_requested.set()
                            break
                        print(f"工作站影子併帳失敗（不影響 Mac 管道）：{type(exc).__name__}: {exc}",
                              file=sys.stderr, flush=True)
                # 總台的主 K 線是對照與匯總的底本：服務中的品種即使 Mac 上已沒有影子在讀（都搬去工作站），
                # 也每輪推進一次，免得停滯告警誤報、compare 拿不到新資料。建造器自帶鎖與節流，失敗只記錄。
                if not stop_requested.is_set():
                    _advance_served_master(live)
                if package_mirror is not None and not stop_requested.is_set():
                    try:
                        package_mirror.run_once(edge_registry or {})
                    except Exception as exc:
                        print(f"策略包匯總失敗（不影響影子）：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                # A safe inspection can succeed while intentionally waiting for
                # the spread-sample release. Keep that receipt separate from a
                # complete pass that ticked every eligible journal.
                if not failed and not stop_requested.is_set():
                    complete = not profile_pending and not replay_pending and not skipped_pipeline_ids
                    _record_shadow_pass(root, complete=complete, pending_reasons=pending_reasons)
                if once:
                    return 1 if failed else 0
                if stop_requested.is_set():
                    break
                stop_requested.wait(poll_seconds)
        finally:
            signal.signal(signal.SIGTERM, previous)
            signal.signal(signal.SIGINT, previous_int)
            for worker in workers.values():
                worker.close()


def _edge_owned_now(root, name):
    """拿到推進鎖後再讀一次登記；讀不懂 ⟹ 當作歸工作站（寧可不推）。"""
    try:
        return edge_owned(read_edge_registry(root).get(name))
    except EdgeRegistryError:
        return True


def _release_edge_worker(workers, name):
    worker = workers.pop(name, None)
    if worker is not None:
        worker.close()


def _shadow_write_lease(owner, ledger_root=None):
    """Lease only the complete ledger transaction, never the idle poll sleep."""
    if ledger_root is None:
        return nullcontext()
    from .pass_receipt import configured_ledger_root
    try:
        official_root = configured_ledger_root(config.ROOT, config.settings())
    except Exception as exc:
        raise RuntimeError("無法確認影子賬本歸屬，拒絕在未取得寫入租約時運行") from exc
    if Path(ledger_root).resolve() != official_root:
        return nullcontext()
    try:
        admission_root = Path(config.path("runs_dir")) / "_operations"
    except Exception as exc:
        raise RuntimeError("無法解析影子寫入租約位置") from exc
    from ..operations.admission import AdmissionGate
    return AdmissionGate(admission_root).work_lease(owner)


def _journaled(root, pipelines, owner, lease_id, kind, ref=None):
    """Journal protected-ledger changes made inside an official write lease (ruling 2026-11-23)."""
    if lease_id is None:
        return nullcontext()
    from .ledger_writes import record_writes
    return record_writes(config.ROOT, root, pipelines, owner=owner, lease_id=lease_id, kind=kind, ref=ref)


def _gap_wait_reason(report):
    """Summarize the actual missing spread-sample buckets for manager status."""
    symbols = report.get("symbols") or {}
    pending = []
    for symbol, item in sorted(symbols.items()):
        missing = sorted(item.get("missing_buckets") or [])
        if missing:
            pending.append(f"{symbol} 缺 {','.join(missing)}")
        elif not item.get("ready"):
            pending.append(f"{symbol} 尚未足額")
    if report.get("error"):
        pending.append(str(report["error"]))
    return "等待 Real03 點差樣本：" + ("；".join(pending) if pending else "安全門尚未就緒")


def _record_shadow_pass(root, *, complete, pending_reasons):
    """Persist an out-of-ledger safe inspection and, separately, full-pass time."""
    import fcntl
    import json
    import os
    import tempfile
    from datetime import datetime, timezone
    from .pass_receipt import RECEIPT_SCHEMA, CURRENT_SOURCE_SHA256, configured_ledger_root
    ledger_root = Path(root).resolve()
    project_root = Path(config.ROOT).resolve()
    if ledger_root != configured_ledger_root(project_root, config.settings()):
        return None
    path = project_root / ".cache" / "service-manager" / "services" / "shadow-work.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            current = {}
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        from .pass_receipt import validated_receipt
        current = validated_receipt(current, ledger_root)
        payload = {**current, "schema": RECEIPT_SCHEMA,
                   "ledger_root": str(ledger_root),
                   "source_sha256": CURRENT_SOURCE_SHA256,
                   "last_inspection_utc": now,
                   "inspection_state": "complete" if complete else "waiting",
                   "pending_reasons": list(dict.fromkeys(str(item) for item in pending_reasons if item)),
                   "active_pipeline_count": len(list(journals(root)))}
        if complete:
            payload["last_complete_pass_utc"] = now
        fd, tmp = tempfile.mkstemp(prefix=".shadow-work-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)


def _auto_enroll(root, settings):
    from ..web.research_service import snapshot
    from .enrollment_service import scan_once

    view = snapshot(config.path("runs_dir"))
    if not view["available"] or view["bursts"] is None:
        raise ValueError("請先確認研究派工已就緒，並完成工作站負載核對")
    with _shadow_write_lease("shadow-manual-scan", root):
        return scan_once(root, settings, view)


def command(args):
    settings = config.settings()
    root = journal_root(settings)
    try:
        if args.shadow_action == "add":
            from .enroll import _scan_lock
            with _shadow_write_lease("shadow-manual-add", root), _scan_lock(root):
                _add(args, root, settings)
        elif args.shadow_action == "run":
            from .enrollment_service import Enrollment
            from .compose import build_feed
            from .feed import GapSpreadReleaseGate
            live, state_file = paths_from_settings(settings, config.ROOT)
            # 與工作站影子進程共用同一個組裝函式（設計 §10.2），兩邊不會各抄一份而走樣。
            feed = build_feed(settings, live, state_file)
            live_store, broker_empty, raw_live, symbols = feed.live, feed.broker_empty, feed.raw_live, feed.symbols
            routes, closures, delay_s = feed.routes, feed.closures, feed.delay_s
            incremental_bars, incremental_bars_audit_every = feed.incremental_bars, feed.incremental_bars_audit_every
            # Keep the historical two-symbol profile checks while gating/replaying
            # only protected symbols that are not served by failover.
            protected_non_failover = any(
                not (routes.get(symbol, {}).get("enabled")
                     and routes.get(symbol, {}).get("mode") == "failover")
                for symbol in GapSpreadReleaseGate.protected_symbols)
            gap_gate = GapSpreadReleaseGate(raw_live, symbols) if protected_non_failover else None
            from .edge_apply import EdgeApplier, edge_data_dir, verify_enabled
            from .package_mirror import PackageMirror
            from ..live.package_cmd import packages_dir
            targets = TargetRecorder(targets_root(root, settings))
            mirror = PackageMirror(root, edge_data_dir(settings), packages_dir())
            rc = _run(root, live_store, once=args.once, poll_seconds=args.poll_seconds,
                      closures=closures, delay_s=delay_s, hosts=load_hosts(settings),
                      broker_empty=broker_empty, routes=routes, gap_release_gate=gap_gate,
                      incremental_bars=incremental_bars,
                      incremental_bars_audit_every=incremental_bars_audit_every,
                      targets=targets,
                      edge_apply=EdgeApplier(root, edge_data_dir(settings), targets=targets,
                                             verify=verify_enabled(settings), incremental_bars=incremental_bars,
                                             incremental_bars_audit_every=incremental_bars_audit_every,
                                             observer=mirror.observe),
                      package_mirror=mirror,
                      enrollment=None if args.once else Enrollment(root, config.path("runs_dir")))
            if rc:
                sys.exit(rc)
        elif args.shadow_action == "edge":
            from .edge_cmd import command as edge_command
            try:
                edge_command(args, root, settings)
            except RuntimeError as exc:
                sys.exit(f"影子上工作站：{exc}")
        elif args.shadow_action == "auto-enroll":
            print(json.dumps(_auto_enroll(root, settings), ensure_ascii=False, indent=2))
        elif args.shadow_action == "overlap":
            from . import overlap
            overlap.command(args, root)
        elif args.shadow_action == "compare":
            # Replay reads only the ledger; closures only feed the informational hole count.
            journal = journal_for(root, args.name)
            saved, _ = journal.info()
            closures = load_closures((settings.get("shadow") or {}).get("closures", []))
            result = reconcile(journal, closures.get((saved["source"], saved["symbol"]), ()))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result["passed"] is not True:
                sys.exit(1)
        elif args.shadow_action == "deploy-worker":
            from .deploy import deploy
            host = load_hosts(settings).get(args.worker)
            if host is None:
                raise ValueError("找不到工作站")
            print(json.dumps(deploy(host, args.runtime, args.wheels), ensure_ascii=False))
        else:
            if args.name:
                result = journal_for(root, args.name).read_snapshot(limit=-1)
            else:
                result = [{"config": cfg, "status": state} for cfg, state in (j.info() for j in journals(root))]
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except KeyboardInterrupt:
        return
    except (ValueError, OSError, sqlite3.Error) as exc:
        sys.exit(f"影子運行：{exc}")
