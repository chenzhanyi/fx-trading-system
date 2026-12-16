"""Report construction and rendering for the batch coordinator.

Functions accept runtime dependencies explicitly so the coordinator facade can
continue honoring its public monkeypatch points.
"""
from __future__ import annotations


def write_report(report, global_getter):
    global_getter("REPORTS").mkdir(parents=True, exist_ok=True)
    path = global_getter("REPORTS") / f"batch-{report['batch']:02d}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        global_getter("json").dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    global_getter("os").replace(tmp, path)
    md = global_getter("report_to_markdown")(report)
    md_path = global_getter("REPORTS") / f"batch-{report['batch']:02d}.md"
    md_tmp = md_path.with_suffix(".tmp")
    md_tmp.write_text(md, encoding="utf-8")
    global_getter("os").replace(md_tmp, md_path)
    return path


def report_to_markdown(report, global_getter):
    freeze = report.get("freeze_rate") or {"numerator": 0, "denominator": len(report.get("items", []))}
    lines = [f"# 第 {report['batch']:02d} 批報告", "",
             f"- Manifest：`{report.get('manifest_sha256', '')}`",
             f"- 計畫：`{report.get('plan_id', '')}`；生成狀態：`{report.get('generation_state', report.get('state', 'unknown'))}`",
             f"- 已核實凍結：{freeze.get('numerator', 0)}/{freeze.get('denominator', 0)}",
             f"- 停止點：`{report.get('stopped_at') or '無'}`",
             f"- 配額使用（批前/批後）：`{(report.get('quota_before') or {}).get('used_percent', '未知')}%` / `"
             f"{(report.get('quota_after') or {}).get('used_percent', '未知')}%`", "",
             "## 生成項目狀態", "", "| 狀態 | 數量 |", "|---|---:|"]
    for category, count in sorted((report.get("generation_counts") or {}).items()):
        lines.append(f"| {category} | {count} |")
    lines.extend(["", "## 四類生成原因", "", "| 分類 | 數量 |", "|---|---:|"])
    for category, count in sorted((report.get("reason_category_counts") or {}).items()):
        lines.append(f"| {category} | {count} |")
    lines.extend(["", "## 尚待核實的生成項目", "", "| 分類 | 數量 |", "|---|---:|"])
    for category, count in sorted((report.get("unresolved_generation_counts") or {}).items()):
        lines.append(f"| {category} | {count} |")
    lines.extend(["", "## 篩查門序分布", "", "| 篩查結果 | 數量 |", "|---|---:|"])
    for category, count in sorted((report.get("screen_category_counts") or {}).items()):
        lines.append(f"| {category} | {count} |")
    review = report.get("first_round_halt_review")
    if review:
        lines.extend(["", "## 舊版首輪停點覆核", "", f"- 原停點：{review['original_reason']}",
                      f"- 覆核時間：{review['reviewed_at']}", f"- 原報告：`{review['backup']}`", "",
                      "| Key | 策略 | 版本 | 舊版處置 | 依據 |", "|---|---|---:|---|---|"])
        labels = {"deferred": "人工暫緩", "closed": "複核結案", "preserved": "保留歷史", "qualified": "已核資格"}
        for item in review["items"]:
            lines.append(f"| {item['key']} | {item['code']} | {item['version']} | "
                         f"{labels.get(item['status'], item['status'])} | {item['reason']} |")
    case_notes = report.get("case_annotations") or {}
    if case_notes:
        lines.extend(["", "## 個案補註（保留原生成結論）", ""])
        for key, note in sorted(case_notes.items()):
            lines.extend([f"### {key}", "", f"{note.get('note', '')}", ""])
            evidence = note.get("readback_evidence")
            if evidence:
                lines.append(f"- 可複核來源：`{evidence.get('path')}`")
                for symbol in ("EURUSD", "XAUUSD"):
                    row = evidence.get(symbol)
                    if row:
                        lines.append(f"- {symbol}：`{row['query']}`，{row['bar_open']}–{row['bar_close']}，"
                                     f"source=`{row['source']}`，volume=`{row['volume']}`")
                lines.append("")
    tracking = report.get("second_round_tracking") or {}
    if tracking:
        lines.extend(["", "## 第二輪資格與原生結論追蹤", "",
                      "此表由唯讀家族賬/稽核核對更新；只有在正式唯一入口執行後才記錄保留段結論。", "",
                      "| Key | 代號 | 版本 | 品種 | 家族 | 追蹤狀態 | 保留段成交數 | 期望點數 | 原生事件 | 原因 |",
                      "|---|---|---:|---|---|---|---:|---:|---|---|"])
        for key, row in sorted(tracking.items()):
            native = row.get("native_result") or {}
            holdout = native.get("holdout") or {}
            lines.append(f"| {key} | {row.get('code', '')} | {row.get('version', '')} | {row.get('symbol', '')} | "
                         f"{row.get('family_id', '')} | {row.get('state', '')} | "
                         f"{holdout.get('n_trades', '')} | {holdout.get('expectancy_pips', '')} | "
                         f"{native.get('event', '')} | {native.get('reason', '')} |")
    lines.extend(["", "## 影子管道核實（唯讀；按代號／版本／品種精確配對）", "",
                  "| Key | Code | Version | Symbol | Native state | Pipeline | Configured source | Observed source(s) | Compute location | New pipeline SHA | Old SHA | Reason |",
                  "|---|---|---:|---|---|---|---|---|---|---|---|---|"])
    for key, ev in sorted((report.get("shadow_evidence") or {}).items()):
        sources = ev.get("observed_source_counts") or ev.get("observed_market_source") or "尚無行情觀測"
        if isinstance(sources, dict):
            sources = global_getter("json").dumps(sources, ensure_ascii=False, sort_keys=True)
        sha_observation = ev.get("new_pipeline_sha_observation") or {}
        pipeline_sha = {name: (value or {}).get("sha256", "—")[:12]
                        for name, value in (sha_observation.get("files") or {}).items()}
        if not pipeline_sha and ev.get("new_pipeline_sha_error"):
            pipeline_sha = ev["new_pipeline_sha_error"]
        else:
            pipeline_sha = (global_getter("json").dumps(pipeline_sha, ensure_ascii=False, sort_keys=True)
                            if pipeline_sha else "—")
        lines.append(f"| {key} | {ev.get('code', '')} | {ev.get('version', '')} | {ev.get('symbol', '')} | "
                     f"{ev.get('state', '')} | {ev.get('pipeline_id', '')} | "
                     f"{ev.get('configured_market_source', ev.get('configured_source', ''))} | "
                     f"{sources} | {ev.get('calculation_location', '尚未建立') } | {pipeline_sha} | "
                     f"{'異常' if ev.get('old_ledger_changed_files_at_observation') else '影子服務寫入' if ev.get('old_ledger_unchanged_at_observation') is False else '一致' if ev.get('old_ledger_unchanged_at_observation') is True else '—'} | "
                     f"{ev.get('reason', '')} |")
    lines.extend(["", "## 逐項結果", "", "| Key | 品種 | 代號 | 指紋 | 凍結 | 生成原因 | A/B | 篩查結果 | 停門 | 家族 N | 派工位置 |",
                  "|---|---|---|---|---:|---|---|---|---|---:|---|"])
    locks, screen = report.get("source_locks") or {}, report.get("screen") or {}
    items = {row.get("key"): row for row in report.get("items", [])}
    for key in report.get("keys", []):
        item, outcome, lock = items.get(key, {}), screen.get(key, {}), locks.get(key, {})
        code = item.get("code") or outcome.get("code") or ""
        category = outcome.get("category", outcome.get("state", "not_screened"))
        lines.append(f"| {key} | {lock.get('index_symbol', '')} | {code} | {lock.get('fingerprint', '')} | "
                     f"{'是' if item.get('freeze_evidence') else '否'} | "
                     f"{item.get('generation_category', '未生成')} | {outcome.get('classification', '')} | "
                     f"{category} | {outcome.get('stopped_at', '')} | "
                     f"{outcome.get('family_n', '')} | "
                     f"{outcome.get('dispatch_worker', '')} |")
    lines.extend(["", "## 四本既有影子賬本 SHA256（含 WAL）", "",
                  "本工具僅讀取實體檔案，沒有寫入這些賬本。自 2026-11-23 裁定起，賬本只允許由影子服務改動："
                  "批前到批後的變化須能由影子服務寫入日誌逐筆接上。", ""])
    before = (report.get("old_ledgers_before") or {}).get("sha256", {})
    after = (report.get("old_ledgers_after") or {}).get("sha256", {})
    lines.extend(["| File | Before SHA256 | After SHA256 |", "|---|---|---|"])
    for path in sorted(set(before) | set(after)):
        lines.append(f"| `{path}` | `{before.get(path)}` | `{after.get(path)}` |")
    integrity = report.get("old_ledger_integrity")
    if integrity is not None:
        if "ok" in integrity:
            foreign = integrity.get("foreign_files") or []
            lines.extend(["", f"- 批前後位元組一致：{'是' if integrity.get('unchanged') else '否'}",
                          f"- 變化全部由影子服務寫入日誌接上：{'是' if integrity.get('ok') else '否'}",
                          f"- 非影子服務改動的檔案：{', '.join(foreign) or '無'}"])
            if integrity.get("error"):
                lines.append(f"- 檢查錯誤：{integrity['error']}")
        else:
            lines.extend(["", f"- 批前後一致：{'是' if integrity.get('unchanged') else '否'}",
                          f"- 異常變動檔案：{', '.join(integrity.get('changed_files') or []) or '無'}"])
    review = report.get("ledger_halt_review")
    if review:
        lines.extend(["", "## 停批覆核（保護賬本）", "",
                      f"- 原停批原因：{review.get('original_reason')}",
                      f"- 裁定日期：{review.get('ruling_date')}；規則：{review.get('rule')}",
                      f"- 覆核時間：{review.get('reviewed_at')}；結論：{review.get('verdict')}",
                      f"- 證據：{', '.join(review.get('evidence_paths') or [])}"])
    lines.append("")
    return "\n".join(lines)


def second_round_pending(screen):
    """Only published first-round candidates enter the guarded holdout tracker."""
    return {key: {"state": "awaiting_holdout"}
            for key, row in screen.items()
            if row.get("category") == "first_round_pass" and row.get("first_round_passed") is True}


def build_report(manifest, batch, final, active, screen, receipts, source_check, old_after,
                 *, global_getter, shadow_evidence=None):
    items = final.get("items", [])
    item_by_key = {row.get("key"): row for row in items}
    for key, row in item_by_key.items():
        code = row.get("code")
        if code and row.get("status") != "done" and not row.get("generation_evidence"):
            try:
                detail = global_getter("json_request")(
                    "/api/gen/" + global_getter("urllib").parse.quote(code))
                row["generation_evidence"] = {k: detail.get(k) for k in
                    ("state", "state_note", "last_step_label", "symbol", "origin")}
            except Exception as exc:
                row["generation_evidence"] = {"read_error": str(exc)[:300]}
        row["freeze_evidence"] = global_getter("verified_freeze")(code) if code else None
        row["generation_category"] = global_getter("generation_failure_category")(row)
    frozen = sum(1 for row in item_by_key.values() if row.get("freeze_evidence"))
    reason_names = ("平台缺陷", "提示詞缺口", "材料本身", "資源時限")
    categories = global_getter("collections").Counter({name: 0 for name in reason_names})
    unresolved_generation = global_getter("collections").Counter()
    for row in item_by_key.values():
        category = row.get("generation_category", "狀態未知")
        if category in reason_names:
            categories[category] += 1
        elif category != "已生成":
            unresolved_generation[category] += 1
    screen_categories = global_getter("collections").Counter(
        outcome.get("category", outcome.get("state", "未送篩")) for outcome in screen.values())
    generation_counts = global_getter("collections").Counter(row.get("status", "unknown") for row in items)
    return {"batch": batch["number"], "batch_sha256": batch["sha256"],
            "manifest_sha256": manifest["manifest_sha256"],
            "plan_id": final.get("id"), "started_at": active.get("started_at"),
            "finished_at": global_getter("now")(),
            "generation_state": final.get("state"), "generation_counts": dict(generation_counts),
            "freeze_rate": {"numerator": frozen, "denominator": len(batch["keys"]),
                            "basis": "凍結.json.current 與當前規則單/strategy.py SHA256 一致"},
            "items": items, "keys": batch["keys"], "source_locks": {
                key: {**value, "family_id": batch["family_ids"][key]}
                for key, value in batch["idea_snapshots"].items()},
            "source_validation": source_check, "quota_before": active.get("quota_before"),
            "quota_after": global_getter("read_quota")(),
            "old_ledgers_before": active.get("old_ledgers_before"),
            "old_ledgers_after": old_after, "screen_receipts": receipts, "screen": screen,
            "shadow_evidence": shadow_evidence or {},
            "reason_category_counts": dict(categories),
            "unresolved_generation_counts": dict(unresolved_generation),
            "screen_category_counts": dict(screen_categories),
            "case_annotations": {key: global_getter("CASE_ANNOTATIONS")[key] for key in batch["keys"]
                                 if key in global_getter("CASE_ANNOTATIONS")},
            "second_round_pending": second_round_pending(screen),
            "second_round_native_entry": {
                "command": "python -m fx screen-holdout <family> --symbol <symbol>",
                "authoritative_result": "CLI JSON from fx.screen.v2_second_round.run_family",
                "result_fields_reserved": ["event", "family_id", "symbol", "classification", "holdout"],
                "note": "Second-round results are not inferred from shadow qualification; append the native CLI JSON or failure text only after the guarded entry actually runs.",
            },
            "stopped_at": None,
            "next_action": "second round remains under the native guarded entry; coordinator does not race it"}
