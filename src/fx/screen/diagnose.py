"""唯讀首輪落選歸因。只投影首輪記錄、凍結元資料與調參／派工收據。"""
from __future__ import annotations

import json
import math
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from ..operations.tune_batch import CODE_RE
from . import tune_gate
from .diagnose_sources import (READ_ERRORS, document, historical_sheet, identity, job_errors, job_receipts,
                               sheet_info, tuning_receipts)

HOLDOUT_START = datetime(2024, 1, 1, tzinfo=timezone.utc)
TUNE_RANGE = ("2015-01-01", "2021-01-01")  # End exclusive, matching the registered b_tune window.
NEAR_ZERO_PIPS = 1.0  # Presentation window only. Never used to decide a gate.
UNKNOWN = "未知"
COHORTS = {"current": "目前版本", "stale": "舊版本", "unknown": "版本待核"}
REASONS = {"net": "期望值不為正", "trades": "筆數不足", "lower": "下界不為正", "data": "資料或程式問題",
           "depleted": "模擬餘額耗盡",
           "other_gate": "其他首輪關卡未過"}
BACKLOG = {"waiting_tune": "等調參", "tuning_failed": "調參未過", "stale": "記錄屬舊版本待重篩",
           "tune_upload": "調參傳檔中斷", "tune_memory": "調參記憶體不足",
           "handoff_gap": "自動送篩沒接上", "excluded": "被規則排除", "waiting_screen": "已選參待送篩",
           "dispatched": "已有本版派工", "unknown": "資料待核"}
DIMENSIONS = {"symbol": "品種", "timeframe": "週期", "strategy_type": "策略類型", "source": "收件來源"}


def _obj(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("缺少 UTC 區間")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        if len(value) != 10:
            raise ValueError("時間缺少時區")
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc)


def _safe_ranges(rec):
    """Check provenance before consulting any verdict or score. Unknown windows yield no measurements."""
    ranges = rec.get("ranges")
    if not isinstance(ranges, dict) or not (ranges.keys() & {"tune", "development"}):
        return False
    for name, pair in ranges.items():
        if name not in ("tune", "development", "validate") or not isinstance(pair, list) or len(pair) != 2:
            return False
        try:
            if not _utc(pair[0]) < _utc(pair[1]) <= HOLDOUT_START:
                return False
        except (ValueError, OverflowError):
            return False
    return True


def _source(code, sheet):
    # The intake allocator assigns these prefixes to video IDs and document IDs, respectively.
    if code.startswith("yt_"):
        return "影片"
    if code.startswith("doc_"):
        return "文件"
    return sheet.get("source") or UNKNOWN


def _sheet(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("缺少規則單")
    return sheet_info(path.read_text(encoding="utf-8"))


def _empty_record(code, rec, cohort, matched):
    recorded = identity(rec)
    def label(key, fallback):
        value = rec.get(key)
        return value if isinstance(value, str) and value else matched.get(key) or fallback

    return {"code": code, "version": (recorded or (None,))[0], "cohort": cohort,
            "name": label("name", code), "source": _source(code, matched),
            "symbol": label("symbol", UNKNOWN),
            "timeframe": label("timeframe", UNKNOWN),
            "strategy_type": matched.get("strategy_type") or UNKNOWN, "outcome": "unknown", "reason": "data",
            "detail": "首輪記錄未能核對。", "gate": None, "trades": None, "minimum_trades": None,
            "gross_pips": None, "cost_pips": None, "net_pips": None, "gate_net_pips": None,
            "lower_pips": None, "gap_to_zero_pips": None, "verified_range": False}


def baseline_costs(rec):
    """Only compare costs from one baseline. Never explain a validation failure with tuning costs."""
    if rec.get("ruleset_id") != "two_round_v2" or not _safe_ranges(rec):
        return None
    gates, first = _obj(rec.get("gates")), _obj(rec.get("round1"))
    base_id = "A1" if "A1" in gates else "1"
    base = _obj(gates.get(base_id))
    if not base or (base_id == "1" and "tune" not in rec["ranges"]):
        return None
    net = _number(first.get("expectancy_pips", base.get("expectancy_pips")))
    fields = ("gross_expectancy_pips", "cost_per_trade_pips")
    source = first if any(k in first for k in fields) else base
    gross, cost = (_number(source.get(k)) for k in fields)
    n = base.get("n_trades", first.get("sample_size"))
    result = {"net_pips": net, "gross_pips": gross, "cost_pips": cost, "cost_state": "unknown",
              "cost_effect": None}
    if None in (net, gross, cost) or type(n) is not int or n <= 0:
        return result
    # Preserve recorded fields for audit, but don't infer a cause from inconsistent receipts.
    samples = first.get("sample_size", n)
    if (cost < 0 or type(samples) is not int or samples != n or _number(base.get("expectancy_pips", net)) != net
            or not math.isclose(float(net) + float(cost), gross, rel_tol=1e-10, abs_tol=1e-10)):
        result["cost_state"] = "inconsistent"
        return result
    result["cost_state"] = "verified"
    gate_id = str(rec.get("stopped_at") or "")
    minimum = base.get("threshold_trades")
    if (rec.get("passed") is not True and rec.get("first_round_passed") is not True
            and gate_id in (base_id, "2") and _obj(gates.get(gate_id)).get("status") == "fail"
            and not base.get("balance_depletion") and type(minimum) is int and 0 < minimum <= n and net <= 0):
        result["cost_effect"] = "offset" if gross > 0 else "nonpositive"
    return result


def _evaluate(row, rec):
    if rec.get("code") != row["code"] or not identity(rec) or rec.get("ruleset_id") != "two_round_v2":
        return
    costs = baseline_costs(rec)
    if costs is None:
        row["detail"] = "首輪基準或區間未能核對，略過成績。"
        return
    gates, first = _obj(rec.get("gates")), _obj(rec.get("round1"))
    base_id = "A1" if "A1" in gates else "1"
    base = _obj(gates.get(base_id))
    row["verified_range"] = True
    row.update(costs)
    gate_id = str(rec.get("stopped_at") or "")
    cohort = _obj(rec.get("cohort")).get("status")
    if gate_id in ("5", "A5") and "validate" not in rec["ranges"]:
        row["detail"] = "缺少落選關卡的驗證區間，略過該關成績。"
        return
    gate = _obj(gates.get(gate_id))
    if gate.get("status") == "fail":
        row.update(gate=gate_id, outcome="failed")
        if gate.get("balance_depletion"):
            row.update(reason="depleted", detail=REASONS["depleted"])
            return
    elif cohort == "redundant":
        row.update(gate="A4" if base_id == "A1" else "correlation", outcome="failed", reason="other_gate", detail="去重落選")
        return
    elif rec.get("first_round_passed") is True and rec.get("passed") is True:
        row.update(outcome="passed", reason=None, detail="首輪合格")
        return
    elif cohort in ("pending_cohort", "batch_cancelled") or any(_obj(g).get("status") == "pending_cohort" for g in gates.values()):
        row.update(outcome="pending", reason=None, detail="等待去重或批次已取消")
        return
    else:
        return
    if gate_id not in ("1", "A1", "2", "5", "A5"):
        row.update(reason="other_gate", detail={"3": "成本壓力未過", "A2": "成本壓力未過", "4": "參數鄰域未過",
                                            "A3": "年度穩定性未過", "A4": "去重落選"}.get(gate_id, "其他首輪關卡未過"))
        return
    baseline = gate_id in ("1", "A1", "2")
    metric = row["net_pips"] if baseline else _number(gate.get("expectancy_pips"))
    trades = gate.get("n_trades", first.get("sample_size") if baseline else None)
    floor = gate.get("threshold_trades", base.get("threshold_trades") if baseline else None)
    lower = _number(_obj(gate.get("bootstrap")).get("lower_bound", first.get("lower_bound") if baseline else None))
    row.update(gate_net_pips=metric, trades=trades if type(trades) is int and trades >= 0 else None,
               minimum_trades=floor if type(floor) is int and floor > 0 else None, lower_pips=lower)
    if row["trades"] is None or row["minimum_trades"] is None:
        return
    if trades < floor:
        reason = "trades"
    elif metric is not None and metric <= 0:
        reason = "net"
    elif metric is not None and metric > 0 and lower is not None and lower <= 0:
        reason = "lower"
        row["gap_to_zero_pips"] = abs(lower)
    else:
        return
    row.update(reason=reason, detail=REASONS[reason])


def _backlog(row, current, verified, receipt_rows, jobs, auto_enabled):
    def result(category, detail):
        return {"code": row["code"], "version": current["version"], "record_version": row.get("version"),
                "category": category, "label": BACKLOG[category], "detail": detail}

    if not verified or row.get("reason") == "data":
        return result("unknown", "規則單、校驗或首輪記錄待核。")
    classification = _obj(current.get("screen_v2")).get("classification")
    if classification == "A":
        return result("excluded", "參數全固定，舊版需先轉調參。")
    if jobs:
        state = jobs[-1]["state"]
        if state == "error" and jobs[-1].get("cause") == "eligibility":
            return result("excluded", "本版送篩時缺兩輪制家族、分類或來源證據。")
        return result("dispatched", {"done": "有本版完成收據，目前缺對應首輪記錄。", "error": "本版派工出錯，詳見錯誤名單。",
                                    "running": "本版正在篩選。", "queued": "本版已排隊。",
                                    "skipped": "本版已派工，預檢略過。"}.get(state, "已派工，需核對任務收據。"))
    if classification != "B":
        return result("unknown", "凍結檔未登記兩輪制分類，需核對舊版處置。")
    accepted = [r for r in receipt_rows if r["phase"] != "refused"]
    receipts = accepted or receipt_rows
    if len(receipts) > 1:
        return result("unknown", "同一凍結版本有多份調參收據。")
    if receipts:
        t = receipts[0]
        if t["phase"] == t["plateau"] == "first_batch_fail":
            return result("tuning_failed", "正式調參未選出穩定參數。")
        if t["phase"] == "candidate_not_selected":
            return result("tuning_failed", "正式調參選擇與提名參數不符。")
        if t.get("interruption") == "tune_upload":
            return result("tune_upload", "上傳工作站時曾中斷，請查看原調優批次。")
        if t.get("interruption") == "tune_memory":
            return result("tune_memory", "工作站曾因記憶體不足暫停，請查看原調優批次。")
        if t["phase"] in ("screen", "done"):
            if t["target"] != identity(current) or t["plateau"] != "selected":
                return result("unknown", "選參與送篩版本未能核對。")
            if t["paused"] or auto_enabled is False:
                return result("waiting_screen", "調參批次暫停或自動篩選已關閉。")
            if t["stuck"]:
                return result("handoff_gap", "本版已選參，送篩連續被略過。")
            if t["phase"] == "done":
                return result("dispatched", "原批次已有送篩收據，當前任務簿缺對應完成記錄。")
            return result("waiting_screen", "已選定本版參數，待派工回執。")
        if t["phase"] in ("error", "refused"):
            return result("unknown", "調參派工出錯或登記被退回，未形成高原結論。")
        return result("waiting_tune", "正式調參已登記，等待完成選參。")
    if row.get("cohort") == "stale":
        return result("stale", "只見舊版本的首輪記錄，目前版本待正式調參及篩選。")
    return result("waiting_tune", "未見屬於本版的正式選參收據。")


def _cohort(rows):
    groups = {}
    for axis in DIMENSIONS:
        counts = {}
        for r in rows:
            g = counts.setdefault(r[axis], {"records": 0, "sample": 0, "failed": 0})
            g["records"] += 1
            if r["outcome"] in ("passed", "failed"):
                g["sample"] += 1
                g["failed"] += r["outcome"] == "failed"
        for g in counts.values():
            g.update(failure_rate=g["failed"] / g["sample"] if g["sample"] else None, small_sample=g["sample"] < 10)
        groups[axis] = counts
    near = [r for r in rows if r["reason"] == "lower" and r["gap_to_zero_pips"] <= NEAR_ZERO_PIPS]
    return {"count": len(rows), "reasons": dict(Counter(r["reason"] for r in rows if r["reason"])),
            "groups": groups, "near_misses": sorted(near, key=lambda r: (r["gap_to_zero_pips"], r["code"]))}


def diagnose(strategies_dir: Path, runs_dir: Path, *, tuning_dir=None) -> dict:
    root = Path(strategies_dir).absolute()
    warnings = set()
    rows, backlog, freezes, recorded = [], [], {}, set()
    try:
        head = tune_gate._git(root.parent, "rev-parse", "--verify", "HEAD").decode().strip() if (root.parent / ".git").exists() else None
    except READ_ERRORS:
        head = None
    receipts = tuning_receipts(root.parent, tuning_dir or root.parent / ".cache/tune-batch", warnings)
    jobs, errors, auto_enabled = job_receipts(Path(runs_dir), warnings, project_root=root.parent)
    if root.is_symlink() or not root.is_dir():
        warnings.add("未能讀取策略目錄。")
        directories = []
    else:
        directories = sorted(d for d in root.iterdir() if not d.is_symlink() and d.is_dir() and CODE_RE.fullmatch(d.name))
    for directory in directories:
        code = directory.name
        try:
            freeze = document(directory / "凍結.json") or {}
            current = _obj(freeze.get("current"))
            cur_id = identity(current) if freeze.get("code", code) == code else None
            if freeze and not cur_id:
                warnings.add(f"{code} 的凍結版本無法核對。")
        except READ_ERRORS:
            cur_id, current = None, {}
            warnings.add(f"{code} 的凍結檔無法核對。")
        try:
            rec = document(directory / "篩選記錄.json")
        except READ_ERRORS:
            rec = {}
        if rec is None and not cur_id:
            continue
        try:
            sheet, sheet_hash = _sheet(directory / "規則單.md")
        except READ_ERRORS:
            sheet, sheet_hash = {}, None
            warnings.add(f"{code} 的規則單無法核對。")
        # The verification file is written by the tune-only verifier. Consult identity and verdict only.
        try:
            verify = document(directory / "校驗記錄.json") or {}
            period = _obj(verify.get("data_range"))
            verified = bool(cur_id and identity(verify) == cur_id and cur_id[1] == sheet_hash
                            and _utc(period.get("start")) < _utc(period.get("end")) <= HOLDOUT_START
                            and verify.get("passed") is True)
        except READ_ERRORS:
            verified = False
        if cur_id:
            freezes[code] = cur_id
        recorded_id = identity(rec)
        cohort = "unknown"
        matched = {}
        if recorded_id:
            if cur_id and recorded_id != cur_id:
                cohort = "stale"
            elif cur_id and sheet_hash:
                cohort = "current" if sheet_hash == cur_id[1] else "stale"
            if sheet_hash == recorded_id[1]:
                matched = sheet
            else:
                try:
                    matched = historical_sheet(root.parent, head, code, recorded_id[1])
                except READ_ERRORS:
                    warnings.add(f"{code} 的歷史規則單未能核對。")
        row = _empty_record(code, rec or {}, cohort, matched)
        if rec is not None:
            if rec.get("ruleset_id") in (None, "legacy") and identity(rec) and "gates" in rec:
                row.update(reason=None, outcome="other_rules", detail="屬舊制記錄，沒有兩輪制首輪結果。")
            else:
                _evaluate(row, rec)
            if row.get("cost_state") == "inconsistent":
                warnings.add(f"{code} 的首輪成本和期望值無法核對。")
            if row["reason"] == "data":
                warnings.add(f"{code} 的首輪判定或數值未能完整核對。")
            rows.append(row)
            if row["verified_range"] and row["outcome"] in ("passed", "failed", "pending"):
                recorded.add((code, identity(rec)))
        else:
            row["reason"] = None
        if cur_id and (code, cur_id) not in recorded:
            backlog.append(_backlog(row, current, verified, receipts.get((code, cur_id), []),
                                    jobs.get((code, cur_id), []), auto_enabled))
    return {"frozen": len(freezes), "backlog_counts": dict(Counter(r["category"] for r in backlog)), "cohorts": {k: _cohort([r for r in rows if r["cohort"] == k and r["outcome"] != "other_rules"])
                                                for k in COHORTS}, "records": rows, "backlog": backlog,
            "job_errors": job_errors(errors, jobs, freezes, recorded), "reason_labels": REASONS, "cohort_labels": COHORTS,
            "near_zero_pips": NEAR_ZERO_PIPS, "tune_range": list(TUNE_RANGE),
            "tune_only_review": [{"code": r["code"], "version": r["version"], "cohort": r["cohort"]} for r in rows
                                 if r["verified_range"] and r.get("cost_state") != "verified"],
            "warnings": sorted(warnings)}


def render(data):
    def pips(n):
        return UNKNOWN if n is None else f"{n:.4f}"

    lines = ["第一輪落選原因（點／筆）", f"凍結 {data['frozen']} 份，缺目前版本首輪記錄 {len(data['backlog'])} 份。"]
    for key, c in data["cohorts"].items():
        lines.append(f"\n{COHORTS[key]} · {c['count']} 份")
        for r in data["records"]:
            if r["cohort"] == key:
                lines.append(f"{r['code']} v{r['version'] or '?'}  {r['gate'] or '—'}  {r['detail']}  "
                             f"毛 {pips(r['gross_pips'])}  成本 {pips(r['cost_pips'])}  首輪淨期望 {pips(r['net_pips'])}"
                             + {"offset": "  成本抵銷毛利", "nonpositive": "  扣成本前已無盈利"}.get(r.get("cost_effect"), ""))
        for axis, groups in c["groups"].items():
            for value, g in groups.items():
                rate = "未知" if g["failure_rate"] is None else f"{g['failure_rate']:.1%}"
                lines.append(f"{DIMENSIONS[axis]} {value}　落選 {g['failed']}/{g['sample']}（{rate}）"
                             + ("，小樣本不下結論" if g["small_sample"] else ""))
        lines.append(f"差一點合格（下界距零 ≤ {NEAR_ZERO_PIPS:g} 點，過關須大於零）")
        lines.extend(f"{r['code']} v{r['version']}　門 {r['gate']}　距零 {pips(r['gap_to_zero_pips'])} 點" for r in c["near_misses"])
    lines.append("\n凍結後未篩")
    lines.extend(f"{r['code']} v{r['version']}　{r['label']}　{r['detail']}" for r in data["backlog"])
    lines.append(f"\n篩選任務錯誤 {len(data['job_errors'])} 筆")
    lines.extend(f"{r['id']}　{r['code']} v{r['version']}　{r['detail']}　{r['action_label']}" for r in data["job_errors"])
    lines.append(f"\n待決定是否補量毛值／成本（僅調參段 {TUNE_RANGE[0]} 至 {TUNE_RANGE[1]} 不含）")
    lines.extend(f"{r['code']} v{r['version']}　{COHORTS[r['cohort']]}" for r in data["tune_only_review"])
    return "\n".join([*lines, *data["warnings"]])


def command(args):
    from ..data import config
    strategies = Path(os.environ.get("FX_STRATEGIES_DIR") or config.ROOT / "strategies")
    data = diagnose(strategies, config.path("runs_dir"))
    print(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) if args.json else render(data))
