"""CLI for the opt-in portfolio simulation account."""
from __future__ import annotations

import json
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import sys
from functools import partial
from tempfile import TemporaryDirectory

from .config import Config
from .store import validate_database_path


def add_args(parser):
    commands = parser.add_subparsers(dest="risk_action", required=True)
    commands.add_parser("monitor", help="持續巡檢組合模擬帳戶並處理人工護欄變更")
    status = commands.add_parser("status", help="查看組合模擬帳戶；--advance 才讀取並處理新影子事件")
    status.add_argument("--advance", action="store_true")
    replay = commands.add_parser("replay", help="以已保存的輸入重放組合帳戶")
    compare = commands.add_parser("compare", help="重放並比較組合帳戶結果（預設從最近的重放檢查點開始）")
    compare.add_argument("--full", action="store_true", help="從第一筆輸入完整重放（較慢）")
    resume = commands.add_parser("resume", help="手動恢復新入場")
    halt = commands.add_parser("halt", help="立即停止新入場")
    include = commands.add_parser("include", help="納入一條影子管道")
    include.add_argument("channel")
    exclude = commands.add_parser("exclude", help="排除一條影子管道")
    exclude.add_argument("channel")
    for item in (status, replay, compare, resume, halt, include, exclude):
        item.add_argument("--database", help="覆蓋組合帳戶 SQLite 路徑")
        item.add_argument("--shadow-dir", help="覆蓋影子賬本目錄")
    parser.set_defaults(func=command)


def _project_path(value: str | Path, root: Path) -> Path:
    path = Path(value).expanduser()
    return (path if path.is_absolute() else root / path).resolve()


def _database_target(args, cfg, settings, project_root, database_override=None):
    """Resolve a destination once and preserve every shadow root that applies."""
    selected_raw = args.shadow_dir or os.environ.get("FX_SHADOW_DIR") or (
        settings.get("shadow") or {}).get("directory", "data/shadow")
    configured_raw = (settings.get("shadow") or {}).get("directory", "data/shadow")
    env_raw = os.environ.get("FX_SHADOW_DIR") or configured_raw
    roots = {_project_path(selected_raw, project_root), _project_path(configured_raw, project_root),
             _project_path(env_raw, project_root)}
    raw = database_override if database_override is not None else (args.database or cfg.database)
    if not Path(raw).expanduser().is_absolute():
        raw = project_root / raw
    return validate_database_path(raw, roots, inspect_schema=False), roots


def _pause_callback(official: bool, project_root: Path, settings: dict):
    """Read only already-available pause evidence; never probes a worker or network."""
    if not official:
        return lambda obs, cfg: bool(obs.get("paused", False))
    from ..shadow.pass_receipt import configured_ledger_root, validated_receipt
    from ..shadow import pause_status
    from ..shadow.continuation import GapReplayRelease
    from ..shadow.feed import load_routes, route_pauses

    expected = configured_ledger_root(project_root, settings)
    receipt_path = project_root / pause_status.RECEIPT
    try:
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    receipt = validated_receipt(raw, expected)
    summary = pause_status.summarize(receipt)
    try:
        routes = load_routes()
    except (OSError, ValueError) as exc:
        raise ValueError(f"官方行情路由配置無法核驗：{exc}") from exc
    pending_text = " ".join(str(x) for x in receipt.get("pending_reasons", []))
    old_targets_waiting = (receipt.get("inspection_state") == "waiting" and
                           any(token in pending_text for token in ("Real03", "接續重放", "重放")))
    targets = set(GapReplayRelease.target_pipeline_ids) if old_targets_waiting else set()
    targets.update(name for name in GapReplayRelease.target_pipeline_ids if name in summary.get("by_pipeline", {}))

    def paused(obs, channel_config):
        channel = str(obs.get("id", ""))
        symbol = (channel_config or {}).get("symbol")
        route_paused = route_pauses(routes.get(symbol))
        return bool(obs.get("paused", False) or route_paused or channel in summary.get("by_pipeline", {}) or channel in targets)
    return paused


@contextmanager
def _opening_lock(database, protected_roots, read_only):
    """Share the account's existing writer protocol while inspecting its SQLite/WAL schema."""
    import fcntl

    path = database.with_name(database.name + ".lock")
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        if read_only:
            # A legacy snapshot can be read without creating any sidecars.
            yield
            return
        if database.exists():
            # Do not add a lock beside an unrecognised shadow database.
            # If another opener acquires ownership meanwhile, recheck inside its lock below.
            try:
                validate_database_path(database, protected_roots)
            except ValueError:
                if not path.exists():
                    raise
        database.parent.mkdir(parents=True, exist_ok=True)
        stream = path.open("a+")
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        yield


def _account(args, cfg, settings, project_root, *, database_override=None, database_context=None,
             read_only=False, need_pause_evidence=False):
    from ..shadow.runner import journals
    database, protected_roots = (database_context if database_context is not None else
                                 _database_target(args, cfg, settings, project_root, database_override))
    shadow_root = _project_path(args.shadow_dir or os.environ.get("FX_SHADOW_DIR") or
                                (settings.get("shadow") or {}).get("directory", "data/shadow"), project_root)
    try:
        from ..shadow.pass_receipt import configured_ledger_root
        official = shadow_root == configured_ledger_root(project_root, settings)
    except (OSError, ValueError):
        official = False
    from .account import Account
    capture_pause = partial(_pause_callback, official, project_root, settings) if need_pause_evidence else None
    with _opening_lock(database, protected_roots, read_only):
        return Account(cfg, database, lambda: list(journals(shadow_root)), capture_pause=capture_pause,
                       read_only=read_only, protected_roots=protected_roots), database


def _render_status(data):
    from .labels import reason_label
    state = data["state"]
    decisions = data.get("decisions", [])
    recent = decisions[-5:]
    print("組合模擬帳戶：portfolio-1")
    print(f"淨值：{float(state.get('equity', 0)):,.2f} 美元；峰值：{float(state.get('peak_equity', 0)):,.2f} 美元")
    print(f"今日基準：{float(state.get('day_start_equity', 0)):,.2f} 美元；全停：{'是' if state.get('halted') else '否'}；同步就緒：{'是' if state.get('ready') else '否'}")
    print(f"納入管道：{', '.join(k for k, v in state.get('included', {}).items() if v) or '無'}")
    print(f"持倉／掛單：{len(state.get('positions', {}))}／{len(state.get('orders', {}))}；預約：{sum(r[3] in {'unknown', 'open'} for r in data.get('reservations', []))}")
    if recent:
        print("最近決策：")
        extra_labels = {"source_rejected": "來源策略已拒絕", "position_unavailable": "沒有可減倉或平倉的持倉",
                        "source_order_unreserved": "來源成交缺少帳戶預約", "order_already_terminal": "訂單已終結"}
        for row in recent:
            label = extra_labels.get(row[5], reason_label(row[5])) if row[5] else "接受"
            print(f"  {row[1]} / {row[2]}：{label}")


def command(args):
    from ..data import config as data_config
    try:
        settings = data_config.settings()
        cfg = Config.from_settings(settings)
        if not cfg.enabled:
            print("組合模擬帳戶風控尚未啟用；未建立或修改帳戶資料。")
            return
        root = Path(data_config.ROOT).resolve()
        action = args.risk_action
        if action == "monitor":
            from .service import serve
            serve(settings, root)
            return
        # Validate the user-selected destination before any early-return branch
        # (such as an empty read-only status or missing compare database).
        database_context = _database_target(args, cfg, settings, root)
        configured_db, _ = database_context
        if action == "status" and not args.advance:
            if not configured_db.exists():
                print("組合模擬帳戶尚無資料；使用 `fx risk status --advance` 開始一次觀察。")
                return
        if action == "compare" and not configured_db.exists():
            raise ValueError("組合帳戶資料庫不存在，無法比較")
        if action == "replay" and not configured_db.exists():
            with TemporaryDirectory(prefix="fx-risk-replay-") as temp:
                account, _ = _account(args, cfg, settings, root,
                                      database_override=Path(temp) / "replay.sqlite3",
                                      need_pause_evidence=True)
                result = account.advance()
                _render_status(result)
                print("重放已完成（結果只保存在臨時目錄）。")
            return
        account, database = _account(args, cfg, settings, root, database_context=database_context,
                                     read_only=(action in {"status", "replay", "compare"} and
                                                not (action == "status" and args.advance)),
                                     need_pause_evidence=(action == "status" and args.advance) or action == "include")
        if action == "status":
            if args.advance:
                result = account.advance()
            else:
                result = account.status()
            _render_status(result)
        elif action == "halt":
            _render_status(account.halt())
            print("已持久化全停；舊止損、止盈及減倉照常處理。")
        elif action == "resume":
            _render_status(account.resume())
            print("已記錄手動恢復；後續仍須完成來源同步核對。")
        elif action == "include":
            _render_status(account.include(args.channel))
        elif action == "exclude":
            _render_status(account.exclude(args.channel))
        elif action in {"replay", "compare"}:
            with TemporaryDirectory(prefix="fx-risk-replay-") as temp:
                replay_path = Path(temp) / "replay.sqlite3"
                if action == "replay":
                    result = account.replay(replay_path)
                    _render_status(result)
                    print("重放已完成（結果只保存在臨時目錄）。")
                else:
                    result = account.compare(replay_path, full=bool(getattr(args, "full", False)))
                    if result.get("reason_code") == "SNAPSHOT_ADVANCED":
                        print(result.get("message") or "資料已推進，請對同一快照比較")
                    else:
                        print("組合帳戶 compare：" + ("一致" if result["equal"] else "不一致"))
                    if result.get("checkpoint_event_id") is not None:
                        print(f"從重放檢查點 event_id={result['checkpoint_event_id']} 開始重放（完整重放用 --full）")
                    print(f"快照 cutoff：event_id={result.get('end_event_id')}；"
                          f"input_hash={result.get('input_hash')}；config_hash={result.get('config_hash')}")
                    if result.get("mismatch"):
                        differences = result["mismatch"]
                        print("差異欄位：")
                        for item in differences[:20]:
                            if isinstance(item, dict):
                                field = str(item.get("field", "未知欄位"))
                                field_differences = item.get("differences")
                                if isinstance(field_differences, list):
                                    for difference in field_differences[:8]:
                                        key = str(difference.get("key", "未知欄位"))
                                        expected = json.dumps(difference.get("expected"), ensure_ascii=False, default=str)
                                        actual = json.dumps(difference.get("actual"), ensure_ascii=False, default=str)
                                        print(f"  {field}.{key}：現況={expected[:140]}；重放={actual[:140]}")
                                    if len(field_differences) > 8:
                                        print(f"  {field}：另有 {len(field_differences) - 8} 個不同欄位")
                                    continue
                                expected_value, actual_value = item.get("expected"), item.get("actual")
                                if isinstance(expected_value, dict) and isinstance(actual_value, dict):
                                    keys = sorted(set(expected_value) | set(actual_value))
                                    changed = [key for key in keys if expected_value.get(key) != actual_value.get(key)]
                                    if changed:
                                        for key in changed[:8]:
                                            expected = json.dumps(expected_value.get(key), ensure_ascii=False, default=str)
                                            actual = json.dumps(actual_value.get(key), ensure_ascii=False, default=str)
                                            print(f"  {field}.{key}：現況={expected[:140]}；重放={actual[:140]}")
                                        if len(changed) > 8:
                                            print(f"  {field}：另有 {len(changed) - 8} 個不同欄位")
                                        continue
                                expected = json.dumps(item.get("expected"), ensure_ascii=False, default=str)
                                actual = json.dumps(item.get("actual"), ensure_ascii=False, default=str)
                                detail = item.get("first_difference")
                                if detail:
                                    expected = json.dumps(detail.get("expected"), ensure_ascii=False, default=str)
                                    actual = json.dumps(detail.get("actual"), ensure_ascii=False, default=str)
                                    field += f"[{detail.get('index')}]"
                                print(f"  {field}：現況={expected[:180]}；重放={actual[:180]}")
                            else:
                                print(f"  {str(item)[:180]}")
                        if len(differences) > 20:
                            print(f"  …另有 {len(differences) - 20} 項差異")
                    if result.get("reason_code") == "SNAPSHOT_ADVANCED":
                        sys.exit(2)
                    if not result["equal"]:
                        sys.exit(1)
        else:
            raise ValueError("未知風控操作")
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        sys.exit(f"組合模擬帳戶：{exc}")

