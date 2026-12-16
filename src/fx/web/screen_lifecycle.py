"""Read-only projection of the existing screen, mount and package decisions."""
from __future__ import annotations

import json
from collections import defaultdict

from ..edge import package
from ..live import package_cmd
from ..screen.v2_rules import load_rules
from ..stratgen.freeze import read_freeze
from . import live_mounts

STAGES = (
    ("first", "首輪篩選"), ("correlation", "相關性去重"), ("second", "第二輪保留段驗證"),
    ("shadow", "影子"), ("mount", "掛載資格"), ("package", "策略包核准與簽名"), ("execution", "工作站執行"),
)


def _package_entries(ctx, warnings):
    """Join local approval receipts to the mirror by workstation, package version and pipeline.

    A pipeline can take effect before the entire package. Neither pushing a package nor an
    active_version alone proves a strategy is in use. No gateway, key access or remote calls.
    """
    by_strategy = defaultdict(list)
    try:
        stations = package_cmd.workstations(ctx)
    except (ValueError, OSError):
        warnings.add("工作站名單暫時無法讀取，尚無法確認哪些策略已生效。")
        return by_strategy
    for ws in stations:
        try:
            desk = package_cmd.Desk(ctx, ws)
            mirror = desk.reported()
            if mirror.get("workstation", ws) != ws:
                warnings.add("部分策略包回報的工作站不符，無法確認生效狀態。")
                mirror = {}
            reported = mirror.get("entries") or {}
            receipts = {(a["version"], a["package_sha256"]) for a in desk.approvals()
                        if a.get("kind") in ("review", "special") and a.get("workstation") == ws}
            for version in desk.signed_versions():
                raw, signature = desk.package_bytes(version)
                if not signature or (version, package.package_sha256(raw)) not in receipts:
                    warnings.add("部分策略包缺少相符的核准或簽名記錄，尚無法確認生效狀態。")
                    continue
                manifest = json.loads(raw)
                if manifest["workstation"] != ws or manifest["version"] != version:
                    continue
                for item in manifest["entries"]:
                    pipe = item["pipeline"]
                    if package.is_drill(pipe):
                        continue
                    report = reported.get(pipe) or {}
                    state = (report.get("status") if report.get("version") == version
                             and report.get("strategy_id") == item["strategy_id"] else None)
                    by_strategy[item["strategy_id"]].append((ws, item, state))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            warnings.add("部分工作站的策略包記錄不完整，只列出已核對的生效回報。")
    return by_strategy


def _package_stage(row, directory, judgment, packages):
    version = judgment["version"]
    entries = packages.get(f"{row['code']}:v{version}") or []
    if entries:
        frozen = (read_freeze(directory) or {}).get("current") or {}
        if frozen.get("version") != version:
            return "package", "查閱期間版本已變更，請重新整理"
        matches = [(ws, item, state) for ws, item, state in entries
                   if item["pipeline"] in judgment["shadow_pipelines"] and item.get("version") == version
                   and item.get("strategy") == row["code"]
                   and all(frozen.get(k) and frozen[k] == item.get(k) for k in ("code_sha256", "sheet_sha256"))]
        labels = sorted({f"{ws}（{'紙上' if item['mode'] == 'paper' else '執行'}）"
                         for ws, item, state in matches if state == "active" and item.get("mode") in package.MODES})
        if labels:
            return "execution", "已回報生效：" + "、".join(labels)
        if any(state == "retiring" for _, _, state in matches):
            return "package", "工作站正處理退出中的持倉，未計入執行名單"
        if matches:
            return "package", "已有核准及簽名記錄，未見對應工作站的生效回報"
    return "package", "已符合掛載資格，未見當前版本的核准及簽名記錄"


def _stage(row, directory, mounts, sources):
    lc = row["lifecycle"]
    if lc in ("sheet_only", "load_error", "mismatch", "unfrozen", "builtin"):
        return None
    if row["freeze"].get("deps_changed"):
        return "first", "凍結後相關程式有改動，需重新核對版本"
    if lc in ("pending_cohort", "redundant", "batch_cancelled"):
        return "correlation", row["lifecycle_label"]
    if lc not in ("passed", "historical"):
        return "first", row["lifecycle_label"]

    # Let judge decide preserved legacy results as it does on the mounts page. A missing
    # holdout verdict cannot advance, even if an older shadow has a long history.
    holdout = mounts._judge_kw.get("holdout_fn") or live_mounts.second_round
    result = live_mounts._call(holdout, row["code"], row["freeze"]["version"], "第二輪記錄")
    pipes = sources("pipelines") if result.get("passed") is True else []
    judgment = live_mounts.judge(row, pipes, sources("tradable"), holdout_fn=lambda *_: result,
                                 shadow_fn=mounts._judge_kw.get("shadow_fn"))
    checks = {c["key"]: c for c in judgment["checks"]}
    for check, stage in (("frozen", "first"), ("screen", "first"), ("holdout", "second"), ("shadow", "shadow")):
        if not checks[check]["ok"]:
            return stage, checks[check]["detail"]
    if not judgment["eligible"]:
        return "mount", "、".join(judgment["reasons"])
    return _package_stage(row, directory, judgment, sources("packages"))


def overview(console, mounts, package_context):
    """One explicit page read, independent of queue polling. No lint, new screening or holdout use."""
    warnings = set()
    values = {}
    readers = {"pipelines": mounts._pipelines, "tradable": mounts._tradable,
               "packages": lambda: _package_entries(package_context, warnings)}

    def sources(name):
        if name not in values:
            values[name] = readers[name]()
        return values[name]

    stages = {key: {"key": key, "label": label, "rows": []} for key, label in STAGES}
    omitted = 0
    for directory in console._dirs():
        try:
            row = console._read_strategy(directory, {}, lint_mode="skip")
            stop = _stage(row, directory, mounts, sources)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            warnings.add("部分策略記錄讀取不完整，已暫時略過。")
            stop = None
        if stop is None:
            omitted += 1
            continue
        key, detail = stop
        stages[key]["rows"].append({"code": row["code"], "name": row.get("name"), "symbol": row.get("symbol"),
                                    "version": row["freeze"].get("version"), "detail": detail})
    for stage in stages.values():
        stage["count"] = len(stage["rows"])
    try:
        rules = load_rules().config["second_round"]["shadow"]
        rule = (f"即時觀察滿 {rules['minimum_calendar_months']} 個日曆月、至少平倉 {rules['minimum_closed_trades']} 筆、"
                "對帳全過，期望值不低於首輪下界。")
    except (ValueError, OSError, KeyError, TypeError):
        rule = "暫時無法讀取影子資格條件。"
    return 200, {"stages": list(stages.values()), "omitted": omitted, "shadow_rule": rule,
                 "total": sum(stage["count"] for stage in stages.values()), "warnings": sorted(warnings)}
